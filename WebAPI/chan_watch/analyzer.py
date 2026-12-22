# -*- coding: utf-8 -*-
"""
缠论盘中走势分析引擎（内存级计算，永不写入 DuckDB）。

数据合成链：
1. 从本地 DuckDB 只读加载最近 ``history_limit`` 根已收盘分钟 K 线作为笔/线段/中枢上下文；
2. 拉取麦蕊当日分钟增量（``CMairuiToday`` / ``CMairui`` 兜底），过滤未收盘 bar 后按 ``time_key`` 合并；
3. 获取昨收价 ``prev_close``（优先实时行情快照，回退 DuckDB 最近完整日线收盘价）；
4. 调用 ``CChan.trigger_load`` 仅在内存中完成分型、笔、线段、中枢、买卖点计算；
5. 检测 4 类异动信号（涨跌幅、买卖点、进入/离开最近中枢、同向笔背驰）。
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from ChanAnalyse.Chan import CChan
from ChanAnalyse.ChanConfig import CChanConfig
from ChanAnalyse.Common.CEnum import AUTYPE, DATA_FIELD, DATA_SRC, KL_TYPE, MACD_ALGO
from ChanAnalyse.Common.func_util import is_index_code
from ChanAnalyse.DataAPI.KLineStore import KLineStore, ctime_to_str, str_to_ctime
from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit

from ..bsp_grade import grade_from_feature
from ..bsp_ladder import cal_ladder
from ..bsp_sure import bsp_is_sure
from ..chan_config_store import build_conf
from ..chan_service import PERIOD_MAP, _duckdb_path
from ..serializer import _cfg_for, _serialize_pattern, analyze_bi_divergence

log = logging.getLogger("chan_watch.analyzer")

_BEIJING_TZ = timezone(timedelta(hours=8))

_BSP_LABELS: dict[str, tuple[str, str]] = {
    "1": ("一买", "一卖"),
    "1p": ("盘整一买", "盘整一卖"),
    "2": ("二买", "二卖"),
    "2s": ("类二买", "类二卖"),
    "2p": ("类二买", "类二卖"),  # 兼容别名
    "3": ("三买", "三卖"),
    "3a": ("三买(后)", "三卖(后)"),
    "3b": ("三买(内)", "三卖(内)"),
}

_BSP_SHORT_CODES: dict[str, tuple[str, str]] = {
    "1": ("1B", "1S"),
    "1p": ("PZ-B", "PZ-S"),
    "2": ("2B", "2S"),
    "2s": ("L2B", "L2S"),
    "2p": ("L2B", "L2S"),
    "3": ("3B", "3S"),
    "3a": ("3B(后)", "3S(后)"),
    "3b": ("3B(内)", "3S(内)"),
}

_DEFAULT_HISTORY_LIMITS: dict[str, int] = {
    "5m": 600,
    "15m": 320,
    "30m": 240,
    "60m": 240,
}


def _now_bj() -> datetime:
    return datetime.now(_BEIJING_TZ)


def _format_bsp_types(bsp) -> str:
    is_buy = bool(getattr(bsp, "is_buy", True))
    dir_idx = 0 if is_buy else 1
    raw = []
    for t in getattr(bsp, "type", None) or ():
        val = str(getattr(t, "value", str(t)))
        pair = _BSP_LABELS.get(val)
        if pair is not None:
            raw.append(pair[dir_idx])
        else:
            raw.append(f"{'买' if is_buy else '卖'}{val}")
    return "/".join(dict.fromkeys(raw)) or ("买点" if is_buy else "卖点")


def _format_bsp_codes(bsp) -> str:
    is_buy = bool(getattr(bsp, "is_buy", True))
    dir_idx = 0 if is_buy else 1
    raw = []
    for t in getattr(bsp, "type", None) or ():
        val = str(getattr(t, "value", str(t)))
        pair = _BSP_SHORT_CODES.get(val)
        if pair is not None:
            raw.append(pair[dir_idx])
        else:
            raw.append(f"{val}{'B' if is_buy else 'S'}")
    return "/".join(dict.fromkeys(raw))


def _format_entry_method(method: Optional[str]) -> str:
    if method == "qjt":
        return "区间套递归"
    if method == "aux":
        return "辅助确认"
    return "介入候选"


def _row_to_klu(row: dict[str, Any]) -> CKLine_Unit:
    d: dict[Any, Any] = {
        DATA_FIELD.FIELD_TIME: str_to_ctime(str(row["time_key"])),
        DATA_FIELD.FIELD_OPEN: float(row["open"]),
        DATA_FIELD.FIELD_HIGH: float(row["high"]),
        DATA_FIELD.FIELD_LOW: float(row["low"]),
        DATA_FIELD.FIELD_CLOSE: float(row["close"]),
    }
    for key, field in (
        ("volume", DATA_FIELD.FIELD_VOLUME),
        ("turnover", DATA_FIELD.FIELD_TURNOVER),
        ("turnover_rate", DATA_FIELD.FIELD_TURNRATE),
    ):
        val = row.get(key)
        if val is not None and not (isinstance(val, float) and math.isnan(val)):
            d[field] = float(val)
    return CKLine_Unit(d)


def _klu_to_dict(klu: CKLine_Unit) -> dict[str, Any]:
    return {
        "time_key": ctime_to_str(klu.time),
        "open": float(klu.open),
        "high": float(klu.high),
        "low": float(klu.low),
        "close": float(klu.close),
        "volume": klu.trade_info.metric.get("volume"),
        "turnover": klu.trade_info.metric.get("turnover"),
        "turnover_rate": klu.trade_info.metric.get("turnover_rate"),
    }


def _filter_closed_bar_rows(rows: list[dict[str, Any]], now_bj: datetime) -> list[dict[str, Any]]:
    cutoff = now_bj.strftime("%Y-%m-%d %H:%M:%S")
    # 剔除当日 09:30 / 13:00 尚未走完的开盘点或未来时间戳
    kept: list[dict[str, Any]] = []
    today_prefix = now_bj.strftime("%Y-%m-%d")
    for row in rows:
        tk = str(row.get("time_key") or "")
        if not tk or tk > cutoff:
            continue
        if tk.startswith(today_prefix) and (tk.endswith("09:30:00") or tk.endswith("13:00:00")):
            continue
        kept.append(row)
    return kept


def _fetch_live_quote_prev_close(code: str, target_type: str) -> Optional[float]:
    try:
        from ..data import get_manager

        mgr = get_manager()
        if target_type == "index":
            for q in mgr.get_index_quotes() or []:
                if q.get("code") == code and q.get("prev_close"):
                    return float(q["prev_close"])
            return None
        quotes = mgr.get_quotes([code]) or {}
        q = quotes.get(code)
        if q and q.get("prev_close"):
            return float(q["prev_close"])
    except Exception as exc:  # noqa: BLE001
        log.debug("获取实时昨收失败 code=%s: %s", code, exc)
    return None


def _fetch_today_intraday_rows(code: str, kl_type: KL_TYPE, now_bj: datetime) -> list[dict[str, Any]]:
    today = now_bj.strftime("%Y-%m-%d")
    if not os.environ.get("MAIRUI_LICENCE"):
        return []
    # 统一使用 CMairui（指数自动分流到 /hsindex/history/，个股走 /hsstock/history/）；
    # 不走 /hsstock/today，避免指数代码返回同号个股价格。
    try:
        from ChanAnalyse.DataAPI.MairuiAPI import CMairui

        klus = list(
            CMairui(
                code=code,
                k_type=kl_type,
                begin_date=today,
                end_date=today,
                autype=AUTYPE.NONE,
            ).get_kl_data()
        )
        rows = [_klu_to_dict(k) for k in klus]
        return _filter_closed_bar_rows(rows, now_bj)
    except Exception as exc:  # noqa: BLE001
        log.debug("CMairui 当日取数失败 code=%s: %s", code, exc)
    return []


def load_intraday_klus(
    code: str,
    period: str,
    target_type: str = "stock",
    history_limit: Optional[int] = None,
    now: Optional[datetime] = None,
    *,
    fetch_live: bool = True,
) -> tuple[list[CKLine_Unit], Optional[float], str]:
    """加载历史只读分钟线 + 当日最新分钟线，返回 ``(klus, prev_close, trade_date)``。"""
    kl_type = PERIOD_MAP.get(period)
    if kl_type is None:
        raise ValueError(f"不支持的监测周期: {period}")
    eff_limit = int(history_limit) if history_limit is not None else _DEFAULT_HISTORY_LIMITS.get(period, 240)
    now_bj = now or _now_bj()
    if now_bj.tzinfo is not None:
        now_bj = now_bj.astimezone(_BEIJING_TZ)
    today_str = now_bj.strftime("%Y-%m-%d")
    cutoff_str = now_bj.strftime("%Y-%m-%d %H:%M:%S")

    merged: dict[str, dict[str, Any]] = {}
    prev_close: Optional[float] = None
    db_path = _duckdb_path()
    if os.path.exists(db_path):
        try:
            with KLineStore(db_path, read_only=True) as store:
                df = store.query(code, kl_type.name, AUTYPE.NONE.name)
                if df.empty:
                    df = store.query(code, kl_type.name, AUTYPE.QFQ.name)
                if not df.empty:
                    df = df[df["time_key"].astype(str) <= cutoff_str]
                if not df.empty:
                    tail_df = df.tail(eff_limit)
                    for row in tail_df.to_dict(orient="records"):
                        tk = str(row["time_key"])
                        merged[tk] = row
                # 读取最近早于今日的日线收盘作为昨收基准
                day_df = store.query(code, KL_TYPE.K_DAY.name, AUTYPE.QFQ.name)
                if day_df.empty:
                    day_df = store.query(code, KL_TYPE.K_DAY.name, AUTYPE.NONE.name)
                if not day_df.empty:
                    before_today = day_df[day_df["time_key"] < today_str]
                    ref = before_today if not before_today.empty else day_df
                    prev_close = float(ref.iloc[-1]["close"])
        except Exception as exc:  # noqa: BLE001
            log.warning("只读加载 DuckDB K线失败 code=%s period=%s: %s", code, period, exc)

    if fetch_live:
        live_rows = _fetch_today_intraday_rows(code, kl_type, now_bj)
        for row in live_rows:
            merged[str(row["time_key"])] = row

    live_pc = _fetch_live_quote_prev_close(code, target_type)
    if live_pc is not None and live_pc > 0:
        prev_close = live_pc

    ordered_keys = sorted(merged.keys())[-eff_limit:]
    klus = [_row_to_klu(merged[k]) for k in ordered_keys]
    trade_date = ordered_keys[-1][:10] if ordered_keys else today_str
    return klus, prev_close, trade_date


def run_chan_in_memory(
    code: str,
    period: str,
    klus: list[CKLine_Unit],
) -> Optional[CChan]:
    """用传入的 K 线列表在内存中执行 CChan 计算（不读取任何外部数据库）。"""
    kl_type = PERIOD_MAP.get(period)
    if kl_type is None or len(klus) < 5:
        return None
    # __init__ 时置 trigger_step=True 跳过 self.load()，随后切回 False 让 trigger_load 走全量完结
    conf = CChanConfig(build_conf({"trigger_step": True, "kl_data_check": False}))
    chan = CChan(
        code=code,
        data_src=DATA_SRC.BAO_STOCK,
        lv_list=[kl_type],
        config=conf,
        autype=AUTYPE.NONE,
    )
    chan.conf.trigger_step = False
    chan.trigger_load({kl_type: klus})
    return chan


def _extract_divergence_context(
    bi_list: list[Any],
    chan: Optional[Any],
    zs_list: Optional[list[Any]] = None,
    klus: Optional[list[Any]] = None,
) -> tuple[Optional[list[Any]], Optional[list[Any]], float]:
    """推断中枢列表、K线列表与面积阈值上限（默认 0.85）。"""
    eff_zs = zs_list
    eff_klus = klus
    if chan is not None and (eff_zs is None or eff_klus is None):
        kl_datas = getattr(chan, "kl_datas", None) or {}
        for kl_list in kl_datas.values():
            cand_bis = getattr(kl_list, "bi_list", None)
            if cand_bis is bi_list or (
                cand_bis is not None and len(cand_bis) == len(bi_list) and (not bi_list or cand_bis[-1] is bi_list[-1])
            ):
                if eff_zs is None:
                    eff_zs = list(getattr(kl_list, "zs_list", None) or [])
                if eff_klus is None and hasattr(kl_list, "klu_iter"):
                    try:
                        eff_klus = list(kl_list.klu_iter())
                    except Exception:  # noqa: BLE001
                        eff_klus = None
                break

    area_rate = 0.85
    b_conf = getattr(getattr(getattr(chan, "conf", None), "bs_point_conf", None), "b_conf", None)
    user_rate = getattr(b_conf, "divergence_rate", None) if b_conf is not None else None
    if user_rate is not None:
        try:
            f_rate = float(user_rate)
            if 0 < f_rate and not math.isinf(f_rate) and not math.isnan(f_rate):
                area_rate = min(0.85, f_rate)
        except (TypeError, ValueError):
            pass
    return eff_zs, eff_klus, area_rate


def _analyze_bi_divergence(
    bi_list: list[Any],
    chan: Optional[Any],
    zs_list: Optional[list[Any]] = None,
    klus: Optional[list[Any]] = None,
    *,
    require_momentum_turn: bool = True,
) -> dict[str, Any]:
    if len(bi_list) < 3:
        return {"diverged": None, "reason": "insufficient_bi", "mode": ""}
    eff_zs, eff_klus, area_rate = _extract_divergence_context(
        bi_list, chan, zs_list=zs_list, klus=klus
    )
    return analyze_bi_divergence(
        bi_list,
        zs_list=eff_zs,
        klus=eff_klus,
        area_rate=area_rate,
        peak_rate=0.90,
        require_momentum_turn=require_momentum_turn,
    )


def _bi_divergence_flag(
    bi_list: list[Any],
    chan: Optional[Any],
    zs_list: Optional[list[Any]] = None,
    klus: Optional[list[Any]] = None,
) -> Optional[bool]:
    return _analyze_bi_divergence(bi_list, chan, zs_list=zs_list, klus=klus).get("diverged")


def _format_bi_metric(bi: Any) -> Optional[float]:
    try:
        return float(bi.cal_macd_metric(MACD_ALGO.FULL_AREA, is_reverse=False))
    except Exception:  # noqa: BLE001
        return None


def _limit_ratio(code: str, name: str) -> Decimal:
    """按 A 股板块与 ST 前缀返回涨跌幅限制比例。"""
    clean_name = (name or "").strip().upper()
    if clean_name.startswith(("ST", "*ST")):
        return Decimal("0.05")
    low_code = (code or "").strip().lower()
    if low_code.startswith("bj."):
        return Decimal("0.30")
    digits = low_code.split(".", 1)[-1] if "." in low_code else low_code
    if digits.startswith(("300", "301", "688", "689")):
        return Decimal("0.20")
    return Decimal("0.10")


def _is_stock_at_limit(
    code: str,
    name: str,
    target_type: str,
    price: float,
    prev_close: Optional[float],
) -> bool:
    """判断个股给定价格是否处于当日涨停或跌停价（指数与缺昨收固定返回 False）。"""
    if target_type == "index" or is_index_code(code):
        return False
    if prev_close is None or prev_close <= 0:
        return False
    ratio = _limit_ratio(code, name)
    pc = Decimal(str(prev_close))
    up_price = (pc * (Decimal("1") + ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    down_price = (pc * (Decimal("1") - ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return price >= float(up_price) - 1e-4 or price <= float(down_price) + 1e-4


def evaluate_events(
    code: str,
    name: str,
    target_type: str,
    period: str,
    klus: list[CKLine_Unit],
    chan: Any,
    prev_close: Optional[float] = None,
    pct_threshold: Optional[float] = None,
    sub_chan: Optional[Any] = None,
    sub_kl_type: Optional[KL_TYPE] = None,
) -> list[dict[str, Any]]:
    """对单标的单周期的最新缠论状态与 K 线异动进行规则判定，返回事件列表。

    规则：
    - ``5m`` 周期：仅在出现缠论「预测/未确认」买卖点时推送，跳过涨跌幅、已确认买卖点、中枢进出与背驰；
    - ``15m`` / ``30m`` / ``60m`` 周期：全规则检查；个股处于涨停或跌停状态时跳过同向笔背驰分析。
    """
    if not klus or chan is None:
        return []
    kl_type = PERIOD_MAP.get(period)
    if kl_type is None or kl_type not in chan.kl_datas:
        return []

    kl_list = chan.kl_datas[kl_type]
    last_klu = klus[-1]
    bar_time = str(last_klu.time)
    trade_date = bar_time[:10]
    last_close = float(last_klu.close)
    threshold = float(pct_threshold) if pct_threshold is not None else (
        1.0 if target_type == "index" else 3.0
    )
    is_5m = period == "5m"

    events: list[dict[str, Any]] = []

    # 1. 涨跌幅异动（仅 15m/30m/60m，仅统计相对昨收的涨幅/跌幅异动；不触发单K急涨/急跌）
    if not is_5m and prev_close is not None and prev_close > 0:
        day_pct = (last_close - prev_close) / prev_close * 100.0
        bucket = int(abs(day_pct) // threshold)
        if bucket >= 1:
            sign = "up" if day_pct >= 0 else "down"
            direction = "上涨" if day_pct >= 0 else "下跌"
            dir_flag = "bull" if day_pct >= 0 else "bear"
            cat_label = f"{'涨幅' if day_pct >= 0 else '跌幅'}异动(≥{threshold:.1f}%)"
            detail = (
                f"最新价 {last_close:.2f}，较昨收 {prev_close:.2f} "
                f"{direction} {abs(day_pct):.2f}%（{bar_time}）"
            )
            events.append(
                {
                    "event_type": "pct_move",
                    "event_key": f"pct:{code}:{period}:{trade_date}:day:{sign}:{bucket}",
                    "bar_time": bar_time,
                    "period": period,
                    "direction": dir_flag,
                    "category_label": cat_label,
                    "detail": detail,
                    "title": f"{name}({code}) 日内{direction}触发 {threshold:.1f}% 阈值",
                    "summary": (
                        f"最新价 {last_close:.2f}，较昨收 {prev_close:.2f} "
                        f"{direction} {abs(day_pct):.2f}%（{period} 周期观察，{bar_time}）"
                    ),
                }
            )

    # 2. 缠论买卖点（5m 仅推预测/未确认；15m/30m 含预测与已确认，检查最近 2 根 K 线）
    bs_point_lst = getattr(kl_list, "bs_point_lst", None)
    if bs_point_lst is not None:
        sub_kl = None
        sub_bs_point_lst = None
        sub_bsps = None
        if sub_chan is not None and sub_kl_type is not None:
            try:
                sub_kl = (
                    sub_chan.kl_datas.get(sub_kl_type)
                    if hasattr(sub_chan, "kl_datas")
                    else sub_chan[sub_kl_type]
                )
                if sub_kl is not None:
                    sub_bs_point_lst = getattr(sub_kl, "bs_point_lst", None)
                    if sub_bs_point_lst is not None:
                        sub_bsps = list(sub_bs_point_lst.getSortedBspList())
            except Exception as exc:  # noqa: BLE001
                log.debug("获取子级别买卖点容器失败 code=%s period=%s: %s", code, period, exc)
                sub_kl = None
                sub_bs_point_lst = None
                sub_bsps = None

        if sub_bs_point_lst is not None and hasattr(bs_point_lst, "attach_sub_bspoint_and_annotate"):
            try:
                bs_point_lst.attach_sub_bspoint_and_annotate(sub_bs_point_lst)
            except Exception as exc:  # noqa: BLE001
                log.debug("补跑区间套介入注解失败 code=%s period=%s: %s", code, period, exc)

        bi_list_for_bsp = getattr(kl_list, "bi_list", None)
        bsp_cfg = getattr(bs_point_lst, "config", None)
        latest_idx = getattr(last_klu, "idx", len(klus) - 1)
        for bsp in bs_point_lst.getSortedBspList():
            klu_ref = getattr(bsp, "klu", None) or bsp.bi.get_end_klu()
            bsp_idx = getattr(klu_ref, "idx", -1)
            if bsp_idx < latest_idx - 1:
                continue
            sure = bool(bsp_is_sure(bsp, bs_point_lst))
            if is_5m and sure:
                continue
            is_buy = bool(getattr(bsp, "is_buy", True))
            status_tag = "已确认" if sure else "预测/未确认"
            label = _format_bsp_types(bsp)
            code_tag = _format_bsp_codes(bsp)
            display_label = f"{label}[{code_tag}]" if code_tag else label

            raw_feat = getattr(bsp, "features", None)
            if raw_feat is not None and hasattr(raw_feat, "items"):
                feats = dict(raw_feat.items())
            elif isinstance(raw_feat, dict):
                feats = dict(raw_feat)
            else:
                feats = {}

            try:
                ladder = cal_ladder(
                    bsp,
                    bs_point_lst,
                    bi_list=bi_list_for_bsp,
                    sub_bsps=sub_bsps,
                    kl_type=kl_type,
                    sub_kl_type=sub_kl_type,
                    sub_bs_point_lst=sub_bs_point_lst,
                    sub_kl=sub_kl,
                    bi_list_ref=bi_list_for_bsp,
                    cfg=_cfg_for(bsp, bsp_cfg),
                )
            except Exception as exc:  # noqa: BLE001
                log.debug("计算买卖点阶梯失败 code=%s period=%s: %s", code, period, exc)
                ladder = None

            try:
                grade_info = grade_from_feature(feats, ladder, is_buy, sure)
            except Exception as exc:  # noqa: BLE001
                log.debug("计算买卖点评分失败 code=%s period=%s: %s", code, period, exc)
                grade_info = {
                    "score": 100 if sure else 0,
                    "grade": "很强" if sure else "很弱",
                }

            score = grade_info.get("score")
            grade_cn = grade_info.get("grade")
            entry_hit = bool(feats.get("entry_hit", False))
            entry_method = feats.get("entry_method")
            entry_level = feats.get("entry_level")

            entry_suffix = "·介" if entry_hit else ""
            entry_note = f"有（{_format_entry_method(entry_method)}）" if entry_hit else "无"
            score_tag = f"{score}分" if score is not None else "暂无评分"
            score_detail = (
                f"评分 {score}分（{grade_cn}）"
                if score is not None and grade_cn
                else f"评分 {score_tag}"
            )

            bsp_time = str(klu_ref.time)
            bsp_val = float(klu_ref.low if is_buy else klu_ref.high)
            dir_flag = "bull" if is_buy else "bear"
            cat_label = f"{'缠论买点' if is_buy else '缠论卖点'}·{display_label}{entry_suffix}({status_tag}｜{score_tag})"
            detail = (
                f"{bsp_time} 触发「{status_tag}」{display_label}{entry_suffix}信号，"
                f"信号位 {bsp_val:.2f}（最新收盘 {last_close:.2f}），"
                f"{score_detail}，区间套「介」：{entry_note}"
            )
            events.append(
                {
                    "event_type": "bsp_signal",
                    "event_key": f"bsp:{code}:{period}:{label}:{bsp_time}:{int(sure)}",
                    "bar_time": bsp_time,
                    "period": period,
                    "direction": dir_flag,
                    "category_label": cat_label,
                    "detail": detail,
                    "title": f"{name}({code}) [{period}] 出现{status_tag}缠论{display_label}{entry_suffix}",
                    "summary": f"[{period}] {detail}",
                    "bsp_code": code_tag,
                    "entry": entry_hit,
                    "entry_method": entry_method,
                    "entry_level": entry_level,
                    "score": score,
                    "grade": grade_cn,
                    "ladder": ladder,
                }
            )

    # 3. 离开或进入最近一个中枢区间（仅 15m/30m；5m 不推）
    zs_list = list(getattr(kl_list, "zs_list", None) or [])
    if not is_5m and zs_list and len(klus) >= 2:
        zs = zs_list[-1]
        zs_low = float(zs.low)
        zs_high = float(zs.high)
        if zs_low <= zs_high:
            prev_c = float(klus[-2].close)
            prev_in = zs_low <= prev_c <= zs_high
            curr_in = zs_low <= last_close <= zs_high
            if prev_in and not curr_in:
                is_up = last_close > zs_high
                move_dir = "向上突破离开" if is_up else "向下跌破离开"
                dir_flag = "bull" if is_up else "bear"
                cat_label = f"{move_dir}中枢"
                detail = (
                    f"{bar_time} 收盘 {last_close:.2f} "
                    f"{move_dir}最近中枢区间 [{zs_low:.2f}, {zs_high:.2f}]"
                    f"（前一棒 {prev_c:.2f} 位于中枢内）"
                )
                events.append(
                    {
                        "event_type": "zs_transition",
                        "event_key": (
                            f"zs:{code}:{period}:leave:{bar_time}:"
                            f"{zs_low:.2f}:{zs_high:.2f}"
                        ),
                        "bar_time": bar_time,
                        "period": period,
                        "direction": dir_flag,
                        "category_label": cat_label,
                        "detail": detail,
                        "title": f"{name}({code}) [{period}] {move_dir}最近中枢",
                        "summary": f"[{period}] {detail}",
                    }
                )
            elif not prev_in and curr_in:
                from_side = "自上方回落进入" if prev_c > zs_high else "自下方回抽进入"
                cat_label = f"{'回落' if prev_c > zs_high else '回抽'}进入中枢"
                detail = (
                    f"{bar_time} 收盘 {last_close:.2f} "
                    f"{from_side}最近中枢区间 [{zs_low:.2f}, {zs_high:.2f}]"
                    f"（前一棒 {prev_c:.2f}）"
                )
                events.append(
                    {
                        "event_type": "zs_transition",
                        "event_key": (
                            f"zs:{code}:{period}:enter:{bar_time}:"
                            f"{zs_low:.2f}:{zs_high:.2f}"
                        ),
                        "bar_time": bar_time,
                        "period": period,
                        "direction": "neutral",
                        "category_label": cat_label,
                        "detail": detail,
                        "title": f"{name}({code}) [{period}] {from_side}最近中枢",
                        "summary": f"[{period}] {detail}",
                    }
                )

    # 4. 与对比同向笔出现背驰（仅 15m/30m/60m；5m 不推，涨跌停个股跳过背驰）
    bi_list = list(getattr(kl_list, "bi_list", None) or [])
    if not is_5m and len(bi_list) >= 3:
        cur_bi = bi_list[-1]
        latest_idx = getattr(last_klu, "idx", len(klus) - 1)
        cur_end_klu = cur_bi.get_end_klu()
        cur_end_idx = getattr(cur_end_klu, "idx", -1)
        at_limit = _is_stock_at_limit(
            code, name, target_type, last_close, prev_close
        ) or _is_stock_at_limit(
            code, name, target_type, float(cur_end_klu.close), prev_close
        )
        if cur_end_idx >= latest_idx - 2 and not at_limit:
            div_info = _analyze_bi_divergence(
                bi_list, chan, zs_list=zs_list, klus=klus
            )
            if div_info.get("diverged") is True:
                prev_ref_bi = div_info.get("prev_bi") or bi_list[-3]
                mode = str(div_info.get("mode") or "3bi")
                is_down_bi = bool(cur_bi.is_down())
                is_sure = bool(getattr(cur_bi, "is_sure", False))
                status_cn = "已确认" if is_sure else ("底背驰观察" if is_down_bi else "顶背驰观察")
                dir_cn = f"{'向下笔' if is_down_bi else '向上笔'}({status_cn})"
                dir_flag = "bull" if is_down_bi else "bear"
                cat_label = "底背驰" if is_down_bi else "顶背驰"
                ref_label = "中枢进入笔" if mode == "zs" else "前一同向笔"
                div_kind = "中枢背驰" if mode == "zs" else "盘整背驰"
                action_cn = "跌破" if is_down_bi else "突破"
                bar_color_cn = "绿柱面积" if is_down_bi else "红柱面积"
                cur_begin_t = str(cur_bi.get_begin_klu().time)
                cur_end_t = str(cur_end_klu.time)
                metric_parts: list[str] = []
                cur_area = div_info.get("cur_area")
                prev_area = div_info.get("prev_area")
                if cur_area is not None and prev_area is not None:
                    metric_parts.append(f"{bar_color_cn} {cur_area:.3f} vs {prev_area:.3f}")
                cur_peak = div_info.get("cur_peak")
                prev_peak = div_info.get("prev_peak")
                if cur_peak is not None and prev_peak is not None:
                    metric_parts.append(f"峰值 {cur_peak:.3f} vs {prev_peak:.3f}")
                cur_dif = div_info.get("cur_dif")
                prev_dif = div_info.get("prev_dif")
                if cur_dif is not None and prev_dif is not None:
                    metric_parts.append(f"DIF {cur_dif:+.3f} vs {prev_dif:+.3f}")
                metric_note = f"，{'，'.join(metric_parts)}" if metric_parts else ""
                detail = (
                    f"当前{dir_cn}（{cur_begin_t} -> {cur_end_t}，"
                    f"末值 {cur_bi.get_end_val():.2f}）{action_cn}{ref_label}"
                    f"（末值 {prev_ref_bi.get_end_val():.2f}）并出现{div_kind}"
                    f"{metric_note}"
                )
                events.append(
                    {
                        "event_type": "bi_divergence",
                        "event_key": f"div:{code}:{period}:{'down' if is_down_bi else 'up'}:{cur_begin_t}:{cur_end_t}",
                        "bar_time": cur_end_t,
                        "period": period,
                        "direction": dir_flag,
                        "category_label": cat_label,
                        "detail": detail,
                        "title": f"{name}({code}) [{period}] {div_kind}出现{cat_label}",
                        "summary": f"[{period}] {detail}",
                    }
                )

    # 5. K 线买卖形态信号（仅 30m / 60m；5m / 15m 不推）
    if period in ("30m", "60m") and hasattr(kl_list, "klu_iter"):
        try:
            patterns = _serialize_pattern(kl_list)
        except Exception as exc:  # noqa: BLE001
            log.debug("买卖形态检测失败 code=%s period=%s: %s", code, period, exc)
            patterns = []
        latest_bar_idx = len(klus) - 1
        qual_map = {"strong": "强", "medium": "中", "weak": "弱"}
        for p in patterns:
            is_buy = p.get("direction") != "sell"
            dir_flag = "bull" if is_buy else "bear"
            dir_cn = "买点" if is_buy else "卖点"
            p_type = str(p.get("type") or "")
            p_name = str(p.get("name") or p_type)

            if (
                p.get("confirmed") is True
                and not p.get("invalid")
                and int(p.get("confirm_idx", -999)) >= latest_bar_idx - 1
            ):
                c_idx = int(p["confirm_idx"])
                pat_time = (
                    str(klus[c_idx].time)
                    if 0 <= c_idx < len(klus)
                    else str(p.get("confirm_time") or bar_time)
                )
                score = p.get("score")
                qual_cn = qual_map.get(str(p.get("qual") or ""), "")
                score_tag = f"{score}分" if score is not None else "暂无评分"
                score_detail = (
                    f"评分 {score}分（{qual_cn}）"
                    if score is not None and qual_cn
                    else f"评分 {score_tag}"
                )
                price_val = float(p.get("price") or last_close)
                cat_label = f"{dir_cn}形态·{p_name}(已确认｜{score_tag})"
                detail = (
                    f"{pat_time} 触发「已确认」{dir_cn}形态「{p_name}」，"
                    f"确认价 {price_val:.2f}（最新收盘 {last_close:.2f}），{score_detail}"
                )
                events.append(
                    {
                        "event_type": "pattern_signal",
                        "event_key": f"pat:{code}:{period}:{p_type}:{p.get('direction', 'buy')}:{pat_time}:confirmed",
                        "bar_time": pat_time,
                        "period": period,
                        "direction": dir_flag,
                        "category_label": cat_label,
                        "detail": detail,
                        "title": f"{name}({code}) [{period}] 出现已确认{dir_cn}形态「{p_name}」",
                        "summary": f"[{period}] {detail}",
                        "pattern_type": p_type,
                        "pattern_name": p_name,
                        "confirmed": True,
                        "score": score,
                    }
                )
            elif isinstance(p.get("predict"), dict):
                pred = p["predict"]
                tiers = pred.get("tiers") or []
                pending_items = (
                    [t for t in tiers if isinstance(t, dict) and t.get("outcome") == "pending"]
                    if tiers
                    else ([pred] if pred.get("outcome") == "pending" else [])
                )
                for item in pending_items:
                    pre_idx = int(item.get("pre_idx", -999))
                    if pre_idx < latest_bar_idx - 1:
                        continue
                    tier = item.get("tier")
                    tier_suffix = f"{tier}°" if tier is not None else ""
                    pre_name = f"{p_name}-预{tier_suffix}"
                    pre_time = (
                        str(klus[pre_idx].time)
                        if 0 <= pre_idx < len(klus)
                        else str(item.get("pre_time") or bar_time)
                    )
                    pre_score = item.get("pre_score")
                    pre_price = float(item.get("pre_price") or last_close)
                    pre_ref = float(
                        pred.get("pre_ref_price")
                        or p.get("ref_line_low")
                        or pre_price
                    )
                    score_tag = f"{pre_score}分" if pre_score is not None else "暂无评分"
                    cat_label = f"{dir_cn}形态·{pre_name}(预测中｜{score_tag})"
                    detail = (
                        f"{pre_time} 触发「预测中」{dir_cn}形态「{pre_name}」，"
                        f"预测价 {pre_price:.2f}，参考位 {pre_ref:.2f}（最新收盘 {last_close:.2f}），"
                        f"评分 {score_tag}"
                    )
                    events.append(
                        {
                            "event_type": "pattern_signal",
                            "event_key": f"pat:{code}:{period}:{p_type}:{p.get('direction', 'buy')}:{pre_time}:pending{tier_suffix}",
                            "bar_time": pre_time,
                            "period": period,
                            "direction": dir_flag,
                            "category_label": cat_label,
                            "detail": detail,
                            "title": f"{name}({code}) [{period}] 出现预测中{dir_cn}形态「{pre_name}」",
                            "summary": f"[{period}] {detail}",
                            "pattern_type": p_type,
                            "pattern_name": pre_name,
                            "confirmed": False,
                            "score": pre_score,
                        }
                    )

    return events
