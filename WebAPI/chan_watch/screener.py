# -*- coding: utf-8 -*-
"""
缠论盘中预警大模型初筛器（SKILL 驱动）。

在定时任务收集到本轮新增预警候选后：
1. 加载声明式 SKILL ``intraday-trade-screener``（资深缠论分析师 + 大盘强弱风控框架）；
2. 汇总三大指数实时行情与多周期（30m/60m/日线）缠论结构、全市场广度、领涨板块，
   以及各候选标的的多周期缠论结构与本次触发事件；
3. 调用 ``llm_client.complete(..., scene="chan_watch_screen")`` 执行交易/风控初筛，
   输出严格 JSON 决策；
4. 仅放行 LLM 判定 ``send=True`` 的标的进入企微推送与 K 线图渲染。
   当关闭开关、LLM 未配置、调用异常或响应不可解析时优雅降级（fail-open 全量放行）。
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from typing import Any, Optional

from ChanAnalyse.Chan import CChan
from ChanAnalyse.ChanConfig import CChanConfig
from ChanAnalyse.Common.CEnum import AUTYPE, DATA_SRC, KL_TYPE
from ChanAnalyse.DataAPI.KLineStore import KLineStore

from .. import llm_client
from ..agents import skill_loader
from ..bsp_sure import bsp_is_sure
from ..chan_config_store import build_conf
from ..chan_service import PERIOD_MAP, _duckdb_path
from ..disclaimer import FORBIDDEN_WORDS
from ..llm_store import resolve_llm_config
from ..serializer import analyze_bi_divergence
from . import analyzer

log = logging.getLogger("chan_watch.screener")

CHAN_WATCH_SKILL_NAME = "intraday-trade-screener"

_INDEX_META: tuple[tuple[str, str], ...] = (
    ("sh.000001", "上证指数"),
    ("sz.399006", "创业板指"),
    ("sh.000688", "科创50"),
)
_INDEX_CODES = {c for c, _ in _INDEX_META}
_SUMMARY_LEVELS: tuple[str, ...] = ("30m", "60m", "day")
_VALID_ACTIONS = frozenset({"buy_watch", "sell_risk", "index_alert", "ignore"})
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)

_FORBIDDEN_REPLACEMENTS: dict[str, str] = {
    "推荐买入": "可重点观察",
    "满仓": "高关注度",
    "必涨": "具备上行观察条件",
    "稳赚": "赔率相对有利",
    "国家队": "大资金护盘力量",
}

_JSON_OUTPUT_INSTRUCTIONS = """
【严格输出格式要求】
请严格仅输出一个合法的 JSON 对象（不要输出任何 Markdown 解释文字、前后缀或多余内容），字段定义如下：
{
  "market_regime": "强势多头|震荡轮动|弱势退潮|单边下跌",
  "market_strength": "强|中性偏强|中性|中性偏弱|弱",
  "market_summary": "一句话概括当前大盘强弱与盘中操作基调（不超过80字）",
  "decisions": [
    {
      "code": "标的代码（必须与输入候选标的的 code 完全一致）",
      "send": true,
      "action": "buy_watch|sell_risk|index_alert|ignore",
      "confidence": 75,
      "reason": "结合大盘强弱+多周期缠论结构的简明初筛理由与关键观察位/防守位（不超过120字）"
    }
  ]
}
注意：
- `decisions` 必须覆盖输入中的每一个候选标的 `code`；
- `send` 必须是布尔值 `true` 或 `false`；
- `confidence` 必须是 0~100 的整数；
- `reason` 严禁包含任何承诺收益、仓位指令或不可验证归因的禁用词。
""".strip()


def is_screen_enabled() -> bool:
    """读取环境变量 ``CHAN_WATCH_LLM_SCREEN_ENABLED``（默认开启）。"""
    raw = os.environ.get("CHAN_WATCH_LLM_SCREEN_ENABLED", "1")
    return str(raw).strip().lower() not in ("0", "false", "off", "no")


def screen_timeout_seconds() -> float:
    """读取环境变量 ``CHAN_WATCH_LLM_TIMEOUT_SECONDS``（默认 30s，限幅 [5, 120]）。"""
    raw = os.environ.get("CHAN_WATCH_LLM_TIMEOUT_SECONDS", "30")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = 30.0
    return min(120.0, max(5.0, val))


def _is_llm_configured() -> bool:
    """快速探测当前是否已配置可用大模型（PG 不可达时立刻返回 False，无网络请求）。"""
    try:
        return bool(resolve_llm_config())
    except Exception:  # noqa: BLE001
        return False


def _safe_float(v: Any) -> Optional[float]:
    try:
        if v is None or isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _sanitize_forbidden(text: str) -> str:
    """兜底清洗模型输出中偶发的合规禁用词（运行时记 warning，不抛异常）。"""
    cleaned = str(text or "").strip()
    hits = [w for w in FORBIDDEN_WORDS if w in cleaned]
    if hits:
        log.warning("LLM 初筛输出命中合规禁用词 %s，已自动脱敏", hits)
        for word in hits:
            cleaned = cleaned.replace(word, _FORBIDDEN_REPLACEMENTS.get(word, "谨慎观察"))
    return cleaned


def _run_daily_chan_in_memory(code: str, klus: list[Any]) -> Optional[CChan]:
    if len(klus) < 10:
        return None
    conf = CChanConfig(build_conf({"trigger_step": True, "kl_data_check": False}))
    chan = CChan(
        code=code,
        data_src=DATA_SRC.BAO_STOCK,
        lv_list=[KL_TYPE.K_DAY],
        config=conf,
        autype=AUTYPE.QFQ,
    )
    chan.conf.trigger_step = False
    chan.trigger_load({KL_TYPE.K_DAY: klus})
    return chan


def _summarize_chan_level(
    chan: Any,
    kl_type: KL_TYPE,
    klus: Optional[list[Any]] = None,
) -> Optional[dict[str, Any]]:
    """提取单一周期的简洁缠论结构摘要，供 LLM 快速判断位置与力度。"""
    if chan is None:
        return None
    kl_datas = getattr(chan, "kl_datas", None) or {}
    kl_list = kl_datas.get(kl_type)
    if kl_list is None:
        return None

    eff_klus = list(klus) if klus is not None else []
    if not eff_klus and hasattr(kl_list, "klu_iter"):
        try:
            eff_klus = list(kl_list.klu_iter())
        except Exception:  # noqa: BLE001
            eff_klus = []
    if not eff_klus:
        return None

    last_klu = eff_klus[-1]
    last_close = _safe_float(getattr(last_klu, "close", None))
    last_time = str(getattr(last_klu, "time", "") or "")
    last_idx = getattr(last_klu, "idx", len(eff_klus) - 1)

    zs_list = list(getattr(kl_list, "zs_list", None) or [])
    bi_list = list(getattr(kl_list, "bi_list", None) or [])

    last_zs = None
    pos_vs_zs = "无近期中枢"
    if zs_list:
        zs = zs_list[-1]
        z_low = _safe_float(getattr(zs, "low", None))
        z_high = _safe_float(getattr(zs, "high", None))
        if z_low is not None and z_high is not None:
            last_zs = {"low": round(z_low, 2), "high": round(z_high, 2)}
            if last_close is not None:
                if last_close > z_high:
                    pos_vs_zs = "中枢上方"
                elif last_close < z_low:
                    pos_vs_zs = "中枢下方"
                else:
                    pos_vs_zs = "中枢区间内"

    last_bi = None
    div_summary = None
    if bi_list:
        cur_bi = bi_list[-1]
        try:
            b_val = _safe_float(cur_bi.get_begin_val()) if hasattr(cur_bi, "get_begin_val") else None
            e_val = _safe_float(cur_bi.get_end_val()) if hasattr(cur_bi, "get_end_val") else None
            last_bi = {
                "dir": "DOWN" if cur_bi.is_down() else "UP",
                "is_sure": bool(getattr(cur_bi, "is_sure", False)),
                "begin_val": round(b_val, 2) if b_val is not None else None,
                "end_val": round(e_val, 2) if e_val is not None else None,
            }
        except Exception:  # noqa: BLE001
            last_bi = None
        if len(bi_list) >= 3:
            try:
                div = analyze_bi_divergence(bi_list, zs_list=zs_list, klus=eff_klus)
                if div.get("diverged") is True:
                    div_summary = {
                        "diverged": True,
                        "mode": div.get("mode"),
                        "type": "底背驰" if div.get("is_down") else "顶背驰",
                    }
                elif div.get("diverged") is False:
                    div_summary = {"diverged": False, "reason": div.get("reason")}
            except Exception:  # noqa: BLE001
                div_summary = None

    recent_bsp = None
    bs_lst = getattr(kl_list, "bs_point_lst", None)
    if bs_lst is not None and hasattr(bs_lst, "getSortedBspList"):
        try:
            bsps = list(bs_lst.getSortedBspList() or [])
            if bsps:
                last_bsp = bsps[-1]
                bsp_klu = getattr(last_bsp, "klu", None)
                bsp_idx = getattr(bsp_klu, "idx", -999)
                if bsp_idx >= last_idx - 10:
                    recent_bsp = {
                        "label": analyzer._format_bsp_types(last_bsp),
                        "is_buy": bool(getattr(last_bsp, "is_buy", True)),
                        "is_sure": bool(bsp_is_sure(last_bsp, bs_lst)),
                        "time": str(getattr(bsp_klu, "time", "") or ""),
                    }
        except Exception:  # noqa: BLE001
            recent_bsp = None

    return {
        "last_time": last_time,
        "last_close": round(last_close, 2) if last_close is not None else None,
        "last_zs": last_zs,
        "position_vs_zs": pos_vs_zs,
        "last_bi": last_bi,
        "bi_divergence": div_summary,
        "recent_bsp": recent_bsp,
    }


def _get_or_load_level_summary(
    code: str,
    period: str,
    target_type: str,
    now_dt: datetime,
    chan_cache: dict[tuple[str, str], tuple[list[Any], Any, Optional[float]]],
) -> Optional[dict[str, Any]]:
    """优先复用本轮 chan_cache；未命中时只读加载 DuckDB 计算摘要（失败返回 None）。"""
    kl_type = KL_TYPE.K_DAY if period == "day" else PERIOD_MAP.get(period)
    if kl_type is None:
        return None

    cache_key = (code, period)
    if cache_key in chan_cache:
        klus, chan, _ = chan_cache[cache_key]
        if chan is not None and klus:
            return _summarize_chan_level(chan, kl_type, klus)

    if period == "day":
        db_path = _duckdb_path()
        if not os.path.exists(db_path):
            return None
        try:
            with KLineStore(db_path, read_only=True) as store:
                df = store.query(code, KL_TYPE.K_DAY.name, AUTYPE.QFQ.name)
                if df.empty:
                    df = store.query(code, KL_TYPE.K_DAY.name, AUTYPE.NONE.name)
                if df.empty:
                    return None
                rows = df.tail(120).to_dict(orient="records")
            klus = [analyzer._row_to_klu(r) for r in rows]
            chan = _run_daily_chan_in_memory(code, klus)
            if chan is not None:
                chan_cache[cache_key] = (klus, chan, None)
                return _summarize_chan_level(chan, KL_TYPE.K_DAY, klus)
        except Exception as exc:  # noqa: BLE001
            log.debug("加载日线结构摘要失败 code=%s: %s", code, exc)
        return None

    try:
        klus, prev_close, _ = analyzer.load_intraday_klus(
            code,
            period,
            target_type=target_type,
            now=now_dt,
            fetch_live=False,
        )
        if not klus:
            return None
        chan = analyzer.run_chan_in_memory(code, period, klus)
        if chan is not None:
            chan_cache[cache_key] = (klus, chan, prev_close)
            return _summarize_chan_level(chan, kl_type, klus)
    except Exception as exc:  # noqa: BLE001
        log.debug("加载分钟线结构摘要失败 code=%s period=%s: %s", code, period, exc)
    return None


def collect_market_context(
    now_dt: datetime,
    chan_cache: dict[tuple[str, str], tuple[list[Any], Any, Optional[float]]],
) -> dict[str, Any]:
    """汇总大盘实时快照、市场广度、领涨板块与三大指数多周期缠论结构。"""
    index_quotes: list[dict[str, Any]] = []
    breadth_summary: dict[str, Any] = {}
    top_sectors: list[dict[str, Any]] = []

    try:
        from ..data import get_manager

        mgr = get_manager()
        try:
            raw_quotes = mgr.get_index_quotes() or []
            for q in raw_quotes:
                if q.get("code") in _INDEX_CODES:
                    index_quotes.append(
                        {
                            "code": q.get("code"),
                            "name": q.get("name"),
                            "price": _safe_float(q.get("price") or q.get("close")),
                            "pct_chg": _safe_float(q.get("pct_chg") or q.get("change_pct") or q.get("pct")),
                            "prev_close": _safe_float(q.get("prev_close")),
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            log.debug("获取指数实时行情失败: %s", exc)

        try:
            raw_b = mgr.get_breadth() or {}
            up_cnt = raw_b.get("up_count") if raw_b.get("up_count") is not None else raw_b.get("rise")
            dn_cnt = raw_b.get("down_count") if raw_b.get("down_count") is not None else raw_b.get("fall")
            up_ratio = None
            if up_cnt is not None and dn_cnt is not None and (int(up_cnt) + int(dn_cnt)) > 0:
                up_ratio = round(int(up_cnt) / (int(up_cnt) + int(dn_cnt)) * 100.0, 1)
            breadth_summary = {
                "up_count": up_cnt,
                "down_count": dn_cnt,
                "up_ratio_pct": up_ratio,
                "limit_up": raw_b.get("zt_count") if raw_b.get("zt_count") is not None else raw_b.get("limit_up"),
                "limit_down": raw_b.get("dt_count") if raw_b.get("dt_count") is not None else raw_b.get("limit_down"),
            }
        except Exception as exc:  # noqa: BLE001
            log.debug("获取市场广度失败: %s", exc)

        try:
            for s in (mgr.get_sector_ranking(limit=5) or [])[:5]:
                top_sectors.append(
                    {
                        "name": s.get("name") or s.get("sector_name") or s.get("hy"),
                        "pct_chg": _safe_float(s.get("pct_chg") or s.get("change_pct") or s.get("pct")),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            log.debug("获取领涨板块失败: %s", exc)
    except Exception as exc:  # noqa: BLE001
        log.debug("初始化行情管理器失败: %s", exc)

    index_structures: list[dict[str, Any]] = []
    for code, name in _INDEX_META:
        levels: dict[str, Any] = {}
        for p in _SUMMARY_LEVELS:
            s = _get_or_load_level_summary(code, p, "index", now_dt, chan_cache)
            if s is not None:
                levels[p] = s
        if levels:
            index_structures.append({"code": code, "name": name, "levels": levels})

    return {
        "timestamp": now_dt.strftime("%Y-%m-%d %H:%M"),
        "index_quotes": index_quotes,
        "market_breadth": breadth_summary,
        "top_sectors": top_sectors,
        "index_chan_structures": index_structures,
    }


def _derive_price_snapshot(
    code: str,
    active_periods: list[str],
    chan_cache: dict[tuple[str, str], tuple[list[Any], Any, Optional[float]]],
) -> dict[str, Optional[float]]:
    for p in list(active_periods) + ["5m", "15m", "30m", "60m"]:
        entry = chan_cache.get((code, p))
        if not entry:
            continue
        klus, _, prev_close = entry
        if klus:
            last_close = _safe_float(getattr(klus[-1], "close", None))
            pc = _safe_float(prev_close)
            pct = None
            if last_close is not None and pc is not None and pc > 0:
                pct = round((last_close - pc) / pc * 100.0, 2)
            return {
                "last_close": round(last_close, 2) if last_close is not None else None,
                "prev_close": round(pc, 2) if pc is not None else None,
                "pct_chg": pct,
            }
    return {"last_close": None, "prev_close": None, "pct_chg": None}


def build_candidate_payload(
    candidates: list[dict[str, Any]],
    now_dt: datetime,
    active_periods: list[str],
    chan_cache: dict[tuple[str, str], tuple[list[Any], Any, Optional[float]]],
) -> list[dict[str, Any]]:
    """构造交给 LLM 初筛的候选标的结构化载荷。"""
    payload: list[dict[str, Any]] = []
    for target in candidates:
        code = str(target.get("code") or "")
        name = str(target.get("name") or code)
        target_type = str(target.get("target_type") or "stock")
        events_out: list[dict[str, Any]] = []
        for ev in target.get("events") or []:
            ev_item: dict[str, Any] = {
                "period": ev.get("period"),
                "event_type": ev.get("event_type"),
                "direction": ev.get("direction"),
                "category_label": ev.get("category_label"),
                "bar_time": ev.get("bar_time"),
                "detail": ev.get("detail") or ev.get("summary"),
            }
            for k in ("score", "grade", "entry", "entry_method"):
                if ev.get(k) is not None:
                    ev_item[k] = ev.get(k)
            events_out.append(ev_item)

        levels: dict[str, Any] = {}
        for p in _SUMMARY_LEVELS:
            s = _get_or_load_level_summary(code, p, target_type, now_dt, chan_cache)
            if s is not None:
                levels[p] = s

        snap = _derive_price_snapshot(code, active_periods, chan_cache)
        payload.append(
            {
                "code": code,
                "name": name,
                "target_type": target_type,
                "price_snapshot": snap,
                "triggered_events": events_out,
                "multi_level_chan": levels,
            }
        )
    return payload


def _load_skill_system_prompt() -> tuple[str, str]:
    spec = skill_loader.get_skill(CHAN_WATCH_SKILL_NAME)
    if spec is None:
        skill_loader.reload_skills()
        spec = skill_loader.get_skill(CHAN_WATCH_SKILL_NAME)
    if spec is None:
        log.warning("未找到 SKILL=%s，使用精简内置规则兜底", CHAN_WATCH_SKILL_NAME)
        body = (
            "你是资深缠论分析师与交易风控官。"
            "结合大盘强弱与多周期缠论结构（日线/60m/30m），严格过滤噪声预警，"
            "仅放行具备明确结构支撑、合理盈亏比或风控价值的信号。"
        )
        return CHAN_WATCH_SKILL_NAME, f"{body}\n\n{_JSON_OUTPUT_INSTRUCTIONS}"
    return spec.name, f"{spec.content}\n\n{_JSON_OUTPUT_INSTRUCTIONS}"


def _parse_json_object(raw: str) -> Optional[dict[str, Any]]:
    text = str(raw or "").strip()
    if not text:
        return None
    m = _CODE_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _normalize_confidence(raw: Any) -> int:
    try:
        val = int(round(float(raw)))
    except (TypeError, ValueError):
        return 0
    return min(100, max(0, val))


def screen_alert_targets(
    candidates: list[dict[str, Any]],
    *,
    now: datetime,
    active_periods: list[str],
    chan_cache: Optional[dict[tuple[str, str], tuple[list[Any], Any, Optional[float]]]] = None,
) -> dict[str, Any]:
    """加载 ``intraday-trade-screener`` SKILL，交由大模型初筛是否值得推送企微。"""
    all_codes = {str(t.get("code") or "") for t in candidates if t.get("code")}
    if not candidates:
        return {
            "status": "skipped",
            "skill_name": CHAN_WATCH_SKILL_NAME,
            "market_assessment": None,
            "approved_codes": set(),
            "decisions_by_code": {},
            "passed_count": 0,
            "filtered_count": 0,
        }

    if not is_screen_enabled():
        log.info("chan_watch LLM 初筛已通过环境变量关闭，全量放行 %d 个标的", len(all_codes))
        return {
            "status": "disabled",
            "skill_name": CHAN_WATCH_SKILL_NAME,
            "market_assessment": None,
            "approved_codes": all_codes,
            "decisions_by_code": {},
            "passed_count": len(all_codes),
            "filtered_count": 0,
        }

    if not _is_llm_configured():
        log.info("chan_watch 未检测到可用 LLM 配置，初筛降级放行 %d 个标的", len(all_codes))
        return {
            "status": "fallback",
            "skill_name": CHAN_WATCH_SKILL_NAME,
            "market_assessment": None,
            "approved_codes": all_codes,
            "decisions_by_code": {},
            "passed_count": len(all_codes),
            "filtered_count": 0,
        }

    eff_cache = chan_cache if chan_cache is not None else {}
    skill_name, system_prompt = _load_skill_system_prompt()
    market_ctx = collect_market_context(now, eff_cache)
    cand_payload = build_candidate_payload(candidates, now, active_periods, eff_cache)

    user_prompt = json.dumps(
        {
            "task": "请严格按系统提示中的缠论初筛框架，先定性当下大盘强弱，再逐一判断以下候选预警标的是否值得通过企业微信发送给用户。",
            "active_periods": active_periods,
            "market_context": market_ctx,
            "candidates": cand_payload,
        },
        ensure_ascii=False,
        indent=2,
    )

    try:
        raw_reply = llm_client.complete(
            system_prompt,
            user_prompt,
            timeout=screen_timeout_seconds(),
            scene="chan_watch_screen",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("chan_watch LLM 初筛调用失败，降级放行 %d 个标的: %s", len(all_codes), exc)
        return {
            "status": "fallback",
            "skill_name": skill_name,
            "market_assessment": None,
            "approved_codes": all_codes,
            "decisions_by_code": {},
            "passed_count": len(all_codes),
            "filtered_count": 0,
        }

    parsed = _parse_json_object(raw_reply)
    raw_decisions = parsed.get("decisions") if isinstance(parsed, dict) else None
    if not isinstance(parsed, dict) or not isinstance(raw_decisions, list):
        log.warning(
            "chan_watch LLM 初筛返回非合法 JSON，降级放行 %d 个标的；原文截断=%r",
            len(all_codes),
            str(raw_reply)[:240],
        )
        return {
            "status": "fallback",
            "skill_name": skill_name,
            "market_assessment": None,
            "approved_codes": all_codes,
            "decisions_by_code": {},
            "passed_count": len(all_codes),
            "filtered_count": 0,
        }

    market_assessment = {
        "market_regime": _sanitize_forbidden(str(parsed.get("market_regime") or "震荡轮动")),
        "market_strength": _sanitize_forbidden(str(parsed.get("market_strength") or "中性")),
        "market_summary": _sanitize_forbidden(str(parsed.get("market_summary") or "")),
    }

    decisions_by_code: dict[str, dict[str, Any]] = {}
    approved_codes: set[str] = set()
    for item in raw_decisions:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if not code or code not in all_codes:
            continue
        raw_send = item.get("send")
        if isinstance(raw_send, str):
            send_flag = raw_send.strip().lower() in ("true", "1", "yes", "y")
        else:
            send_flag = bool(raw_send)
        action = str(item.get("action") or ("index_alert" if code in _INDEX_CODES else "ignore")).strip()
        if action not in _VALID_ACTIONS:
            action = "ignore" if not send_flag else ("index_alert" if code in _INDEX_CODES else "buy_watch")
        confidence = _normalize_confidence(item.get("confidence"))
        reason = _sanitize_forbidden(str(item.get("reason") or ""))
        decisions_by_code[code] = {
            "code": code,
            "send": send_flag,
            "action": action,
            "confidence": confidence,
            "reason": reason,
        }
        if send_flag:
            approved_codes.add(code)
            log.info(
                "chan_watch 初筛放行 code=%s action=%s conf=%d reason=%s",
                code,
                action,
                confidence,
                reason,
            )
        else:
            log.info(
                "chan_watch 初筛过滤 code=%s action=%s conf=%d reason=%s",
                code,
                action,
                confidence,
                reason,
            )

    filtered_count = len(all_codes - approved_codes)
    return {
        "status": "ok",
        "skill_name": skill_name,
        "market_assessment": market_assessment,
        "approved_codes": approved_codes,
        "decisions_by_code": decisions_by_code,
        "passed_count": len(approved_codes),
        "filtered_count": filtered_count,
    }
