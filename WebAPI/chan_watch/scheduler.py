# -*- coding: utf-8 -*-
"""
缠论走势监测后台调度器。

在 A 股交易时段（北京时间 09:30 - 15:00）：
- 5m：每 5 分钟收盘后分析一次
- 15m：每 15 分钟收盘后分析一次
- 30m：每 30 分钟收盘后分析一次
并将命中信号去重后通过 ``notifier.notify(..., event_type="alert.triggered")`` 推给对应用户（默认路由含企微私聊）。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..chan_service import PERIOD_CANONICAL, PERIOD_MAP, resolve_sub_level
from ..disclaimer import DISCLAIMER
from ..notify import notifier
from . import analyzer, chart_renderer, screener, syncer, watch_store

log = logging.getLogger("chan_watch.scheduler")

_BEIJING_TZ = timezone(timedelta(hours=8))

CHAN_WATCH_ENABLED = os.environ.get("CHAN_WATCH_ENABLED", "1").strip().lower() not in (
    "0",
    "false",
    "off",
    "no",
)
CHAN_WATCH_EOD_REST_ENABLED = os.environ.get(
    "CHAN_WATCH_EOD_REST_ENABLED", "1"
).strip().lower() not in (
    "0",
    "false",
    "off",
    "no",
)
CHAN_WATCH_EOD_REST_AT = os.environ.get("CHAN_WATCH_EOD_REST_AT", "15:45").strip() or "15:45"
try:
    CHAN_WATCH_TICK_SECONDS = max(10, int(os.environ.get("CHAN_WATCH_TICK_SECONDS", "30")))
except ValueError:
    CHAN_WATCH_TICK_SECONDS = 30
try:
    CHAN_WATCH_BAR_SETTLE_SECONDS = min(
        120, max(0, int(os.environ.get("CHAN_WATCH_BAR_SETTLE_SECONDS", "35")))
    )
except ValueError:
    CHAN_WATCH_BAR_SETTLE_SECONDS = 35
try:
    CHAN_WATCH_WINDOW_SECONDS = min(
        300, max(60, int(os.environ.get("CHAN_WATCH_WINDOW_SECONDS", "180")))
    )
except ValueError:
    CHAN_WATCH_WINDOW_SECONDS = 180

# period -> 周期分钟数（60m 另有 A 股非整点小时收盘时刻）
_PERIOD_MINUTES: dict[str, int] = {"5m": 5, "15m": 15, "30m": 30, "60m": 60}
_60M_BAR_SLOTS: tuple[tuple[int, int], ...] = ((10, 30), (11, 30), (14, 0), (15, 0))

# 记录已执行过的 (period, slot_key)，防止 30s 轮询在同一根 K 线窗内重复计算
_LAST_EXECUTED_SLOTS: dict[str, str] = {}
# 记录已完成「收盘后其余股票灌数」的自然日 YYYY-MM-DD
_LAST_EOD_REST_DATE: Optional[str] = None


def _now_bj() -> datetime:
    return datetime.now(_BEIJING_TZ)


def is_trading_window(now: Optional[datetime] = None) -> bool:
    """判断当前是否处于 A 股盘中分析窗口（周一至周五 09:35-11:33 及 13:05-15:03）。"""
    dt = (now or _now_bj()).astimezone(_BEIJING_TZ)
    if dt.weekday() >= 5:
        return False
    hm = dt.hour * 60 + dt.minute
    morning = (9 * 60 + 35) <= hm <= (11 * 60 + 33)
    afternoon = (13 * 60 + 5) <= hm <= (15 * 60 + 3)
    return morning or afternoon


def _slot_key(dt: datetime, period_min: int) -> str:
    floored_min = (dt.minute // period_min) * period_min
    return dt.replace(minute=floored_min, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")


def _slot_dt_for_period(dt: datetime, period: str) -> Optional[datetime]:
    """返回 ``dt`` 所在（或最近刚收盘的）周期 K 线收盘时刻。"""
    dt_bj = dt.astimezone(_BEIJING_TZ)
    if period == "60m":
        candidates = [
            (h, m) for (h, m) in _60M_BAR_SLOTS if (h, m) <= (dt_bj.hour, dt_bj.minute)
        ]
        if not candidates:
            return None
        bh, bm = candidates[-1]
        return dt_bj.replace(hour=bh, minute=bm, second=0, microsecond=0)
    mins = _PERIOD_MINUTES.get(period)
    if not mins:
        return None
    floored_min = (dt_bj.minute // mins) * mins
    return dt_bj.replace(minute=floored_min, second=0, microsecond=0)


def due_periods(
    now: Optional[datetime] = None,
    *,
    respect_slots: bool = True,
) -> list[str]:
    """返回当前时刻应执行的分析周期列表（如 ['5m', '15m', '30m', '60m']）。"""
    dt = (now or _now_bj()).astimezone(_BEIJING_TZ)
    if not is_trading_window(dt):
        return []
    hm = dt.hour * 60 + dt.minute
    # 在周期边界后的 [CHAN_WATCH_BAR_SETTLE_SECONDS, CHAN_WATCH_WINDOW_SECONDS) 窗口内触发一次
    due: list[str] = []
    for period in _PERIOD_MINUTES:
        # 下午开盘 13:00 的 bar 未收盘；60m 仅在 10:30 / 11:30 / 14:00 / 15:00 收盘
        slot_dt = _slot_dt_for_period(dt, period)
        if slot_dt is None:
            continue
        slot = slot_dt.strftime("%Y-%m-%d %H:%M")
        elapsed_sec = (dt - slot_dt).total_seconds()
        # slot_hm 必须是实际有收盘 bar 的时刻（排除 09:30 与 13:00）
        slot_hm = slot_dt.hour * 60 + slot_dt.minute
        if slot_hm in (9 * 60 + 30, 13 * 60):
            continue
        if not (CHAN_WATCH_BAR_SETTLE_SECONDS <= elapsed_sec < CHAN_WATCH_WINDOW_SECONDS):
            continue
        if hm > 11 * 60 + 33 and slot_hm <= 11 * 60 + 30:
            continue
        if respect_slots and _LAST_EXECUTED_SLOTS.get(period) == slot:
            continue
        due.append(period)
    return due


def mark_slot_executed(period: str, now: Optional[datetime] = None) -> None:
    dt = (now or _now_bj()).astimezone(_BEIJING_TZ)
    slot_dt = _slot_dt_for_period(dt, period)
    if slot_dt is not None:
        _LAST_EXECUTED_SLOTS[period] = slot_dt.strftime("%Y-%m-%d %H:%M")


_PERIOD_ORDER: dict[str, int] = {"5m": 0, "15m": 1, "30m": 2, "60m": 3}
_MAX_CHUNK_BYTES = 3500
_ACTION_LABELS: dict[str, str] = {
    "buy_watch": "🟢 关注买点观察",
    "sell_risk": "🔴 风险提示/止盈防守",
    "index_alert": "🏛️ 大盘关键风向",
}


def _infer_direction(ev: dict[str, Any]) -> str:
    d = ev.get("direction")
    if d in ("bull", "bear", "neutral"):
        return d
    text = f"{ev.get('title', '')} {ev.get('summary', '')}"
    if any(k in text for k in ("底背驰", "买", "上涨", "向上突破")):
        return "bull"
    if any(k in text for k in ("顶背驰", "卖", "下跌", "向下跌破")):
        return "bear"
    return "neutral"


def _direction_style(direction: str) -> tuple[str, str, str]:
    """返回 (图标, WeCom font color, 方向中文)。A 股惯例：暖红/橙多、绿空、灰中性。"""
    if direction == "bull":
        return ("🔺", "warning", "看多")
    if direction == "bear":
        return ("▼", "info", "看空")
    return ("🔄", "comment", "中性")


def _analyze_target_resonance(events: list[dict[str, Any]]) -> dict[str, Any]:
    """识别单标的多周期同向共振或同向复合信号（如 5m/15m/30m 顶背驰 + 卖点）。"""
    by_dir: dict[str, list[dict[str, Any]]] = {"bull": [], "bear": []}
    for ev in events:
        d = _infer_direction(ev)
        if d in by_dir:
            by_dir[d].append(ev)

    resonant_dirs: set[str] = set()
    highlights: list[str] = []
    for d, items in by_dir.items():
        if not items:
            continue
        periods = sorted(
            {str(it.get("period") or "5m") for it in items},
            key=lambda p: _PERIOD_ORDER.get(p, 99),
        )
        labels = list(
            dict.fromkeys(
                str(it.get("category_label") or it.get("event_type") or "") for it in items
            )
        )
        if len(periods) >= 2 or len(items) >= 2:
            resonant_dirs.add(d)
            icon, color, dir_cn = _direction_style(d)
            scope = "/".join(periods) + ("多周期" if len(periods) >= 2 else "同周期复合")
            highlights.append(
                f"**<font color=\"{color}\">{icon} {scope}{dir_cn}共振（{' + '.join(labels)}）</font>**"
            )
    return {
        "resonant_dirs": resonant_dirs,
        "highlights": highlights,
    }


def _render_target_block(target: dict[str, Any]) -> str:
    """将单标的同一时间窗口（含 5m/15m/30m）全部异动整合成结构化多行块。"""
    events = sorted(
        target["events"],
        key=lambda e: (
            _PERIOD_ORDER.get(str(e.get("period") or ""), 99),
            str(e.get("event_type") or ""),
        ),
    )
    name = target["name"]
    code = target["code"]
    target_type_cn = "指数" if target["target_type"] == "index" else "个股"
    target_icon = "🏛️" if target["target_type"] == "index" else "📈"

    periods = sorted(
        {str(ev.get("period") or "") for ev in events if ev.get("period")},
        key=lambda p: _PERIOD_ORDER.get(p, 99),
    )
    times = sorted({str(ev.get("bar_time") or "") for ev in events if ev.get("bar_time")})
    latest_time = times[-1] if times else "-"

    resonance = _analyze_target_resonance(events)
    resonant_dirs = resonance["resonant_dirs"]

    # 汇总预警类型（按去重标签展示；若存在同向共振则加粗+颜色强调）
    cat_parts: list[str] = []
    seen_cats: set[str] = set()
    for ev in events:
        cat = str(ev.get("category_label") or ev.get("event_type") or "")
        if cat and cat not in seen_cats:
            seen_cats.add(cat)
            d = _infer_direction(ev)
            icon, color, _ = _direction_style(d)
            part = f"<font color=\"{color}\">{icon} {cat}</font>"
            if d in resonant_dirs:
                part = f"**{part}**"
            cat_parts.append(part)

    lines = [
        f"{target_icon} **{name}** (`{code}`)  ",
        f"**类型**：{target_type_cn}  ",
        f"**名称**：{name}  ",
        f"**时间**：{latest_time}（周期：{'/'.join(periods) or '-'}）  ",
        f"**预警类型**：{' ｜ '.join(cat_parts)}  ",
    ]
    if resonance["highlights"]:
        lines.append(f"🔥 **共振强调**：{'；'.join(resonance['highlights'])}  ")
    lines.append("**预警正文**：")

    for ev in events:
        period = str(ev.get("period") or "")
        d = _infer_direction(ev)
        icon, color, _ = _direction_style(d)
        cat = str(ev.get("category_label") or ev.get("title") or "")
        detail = str(ev.get("detail") or ev.get("summary") or "")
        prefix = f"[{period}] " if period else ""
        is_emph = d in resonant_dirs
        head = f"{prefix}{cat}"
        if is_emph:
            lines.append(
                f"- **<font color=\"{color}\">{icon} {head}</font>**：**{detail}**"
            )
        else:
            lines.append(
                f"- <font color=\"{color}\">{icon} {head}</font>：{detail}"
            )
    llm_review = target.get("llm_review")
    if isinstance(llm_review, dict) and llm_review.get("reason"):
        act_label = _ACTION_LABELS.get(str(llm_review.get("action") or ""), "交易观察")
        conf = llm_review.get("confidence")
        conf_part = f"（置信度 {conf}分）" if conf is not None else ""
        lines.append(f"🧠 **交易初筛**：{act_label}{conf_part}— {llm_review['reason']}")
    return "\n".join(lines)


def _format_consolidated_alerts(
    dt: datetime,
    active_periods: list[str],
    targets: list[dict[str, Any]],
    market_assessment: Optional[dict[str, Any]] = None,
) -> tuple[str, list[dict[str, Any]]]:
    """将单用户本轮命中的所有指数与个股（含 5m/15m/30m）整合为结构化分组消息，按需切片防止超企微 4096 字节限制。"""
    sorted_periods = sorted(active_periods, key=lambda p: _PERIOD_ORDER.get(p, 99))
    hhmm = dt.strftime("%H:%M")
    period_str = "/".join(sorted_periods)
    title = f"📊 缠论走势监测汇总（{hhmm}｜{period_str}）"

    indices = [t for t in targets if t["target_type"] == "index"]
    stocks = [t for t in targets if t["target_type"] != "index"]

    ordered_sections: list[tuple[str, str, list[tuple[str, str]]]] = []
    for t in indices:
        t_periods = sorted(
            {str(ev.get("period") or "") for ev in t.get("events") or [] if ev.get("period")},
            key=lambda p: _PERIOD_ORDER.get(p, 99),
        )
        t_keys = [(str(t["code"]), p) for p in t_periods]
        ordered_sections.append(("🏛️ 指数监测", _render_target_block(t), t_keys))
    for t in stocks:
        t_periods = sorted(
            {str(ev.get("period") or "") for ev in t.get("events") or [] if ev.get("period")},
            key=lambda p: _PERIOD_ORDER.get(p, 99),
        )
        t_keys = [(str(t["code"]), p) for p in t_periods]
        ordered_sections.append(("📈 个股监测", _render_target_block(t), t_keys))

    footer = f"> 监测时间：{dt.strftime('%Y-%m-%d %H:%M')} ｜ 周期：{period_str} ｜ {DISCLAIMER}。"

    banner_line: Optional[str] = None
    if isinstance(market_assessment, dict) and (
        market_assessment.get("market_summary") or market_assessment.get("market_regime")
    ):
        regime = str(market_assessment.get("market_regime") or "震荡轮动")
        strength = str(market_assessment.get("market_strength") or "中性")
        summary = str(market_assessment.get("market_summary") or "")
        suffix = f" — {summary}" if summary else ""
        banner_line = f"🌐 **大盘强弱研判**：{regime}（{strength}）{suffix}"

    chunks: list[dict[str, Any]] = []
    cur_lines: list[str] = [banner_line] if banner_line else []
    cur_chart_keys: list[tuple[str, str]] = []
    cur_header: Optional[str] = None
    cur_first_key = str(targets[0]["events"][0]["event_key"])

    def _flush() -> None:
        if not cur_lines:
            return
        body = "\n\n".join(cur_lines) + f"\n\n{footer}"
        chunks.append(
            {
                "title": title,
                "body": body,
                "event_key": cur_first_key,
                "chart_keys": list(dict.fromkeys(cur_chart_keys)),
            }
        )

    for section_title, block, t_keys in ordered_sections:
        addition_lines = [f"### {section_title}", block] if cur_header != section_title else [block]
        candidate = "\n\n".join(cur_lines + addition_lines) + f"\n\n{footer}"
        if cur_lines and len(candidate.encode("utf-8")) > _MAX_CHUNK_BYTES:
            _flush()
            cur_lines = [f"### {section_title}", block]
            cur_chart_keys = list(t_keys)
            cur_header = section_title
        else:
            cur_lines.extend(addition_lines)
            cur_chart_keys.extend(t_keys)
            cur_header = section_title
    _flush()

    if len(chunks) > 1:
        total_parts = len(chunks)
        for idx, ch in enumerate(chunks, start=1):
            ch["title"] = f"{title} ({idx}/{total_parts})"
    return title, chunks


def _expected_bar_time(period: str, dt: datetime) -> Optional[str]:
    slot_dt = _slot_dt_for_period(dt, period)
    if slot_dt is None:
        return None
    slot_hm = slot_dt.hour * 60 + slot_dt.minute
    if slot_hm in (9 * 60 + 30, 13 * 60):
        return None
    return slot_dt.strftime("%Y-%m-%d %H:%M:00")


def _normalize_bar_time(raw: Any) -> str:
    text = str(raw or "").strip().replace("/", "-")
    if len(text) == 16:
        text += ":00"
    return text


def run_once(
    periods: Optional[list[str]] = None,
    *,
    dry_run: bool = False,
    sync_kline: bool = True,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """执行一轮缠论走势监测：先同步 K 线到 DuckDB，再内存计算缠论并将同一时点全部标的/周期整合推企微。"""
    dt = (now or _now_bj()).astimezone(_BEIJING_TZ)
    today_str = dt.strftime("%Y-%m-%d")
    active_periods = sorted(
        list(periods) if periods is not None else due_periods(dt),
        key=lambda p: _PERIOD_ORDER.get(p, 99),
    )
    if not active_periods:
        return {
            "periods": [],
            "targets": 0,
            "synced_jobs": 0,
            "synced_rows": 0,
            "events": 0,
            "messages_sent": 0,
            "sent": 0,
            "screened_targets": 0,
            "passed_targets": 0,
            "filtered_targets": 0,
            "screener_status": "skipped",
        }

    # 为所有绑定企微的活跃用户确保存在默认三大指数监测
    for uid in watch_store.list_active_owner_ids():
        watch_store.ensure_default_indices(uid)

    subs = watch_store.list_subscriptions(user_id=None, enabled_only=True)
    if not subs:
        return {
            "periods": active_periods,
            "targets": 0,
            "synced_jobs": 0,
            "synced_rows": 0,
            "events": 0,
            "messages_sent": 0,
            "sent": 0,
            "screened_targets": 0,
            "passed_targets": 0,
            "filtered_targets": 0,
            "screener_status": "skipped",
        }

    # 按 (code, period) 缓存 K 线和 CChan 结果，避免多用户重复同步/计算
    chan_cache: dict[tuple[str, str], tuple[list[Any], Any, Optional[float]]] = {}
    should_sync = bool(sync_kline and not dry_run)
    synced_jobs = 0
    synced_rows = 0
    total_events = 0
    messages_sent = 0
    processed_codes: set[str] = set()
    deferred_periods: set[str] = set()
    _eval_params = inspect.signature(analyzer.evaluate_events).parameters
    eval_supports_sub = (
        "sub_chan" in _eval_params
        or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _eval_params.values())
    )

    def _ensure_chan_entry(
        code: str,
        target_period: str,
        target_type: str,
    ) -> tuple[list[Any], Any, Optional[float]]:
        nonlocal synced_jobs, synced_rows
        cache_key = (code, target_period)
        if cache_key in chan_cache:
            return chan_cache[cache_key]
        if should_sync:
            sync_res = syncer.sync_target_period(code, target_period, now=dt)
            synced_jobs += 1
            synced_rows += int(sync_res.get("synced_rows") or 0)
        try:
            klus_res, prev_close_res, _ = analyzer.load_intraday_klus(
                code,
                target_period,
                target_type=target_type,
                now=dt,
                fetch_live=not should_sync,
            )
            chan_res = analyzer.run_chan_in_memory(code, target_period, klus_res)
        except Exception as exc:  # noqa: BLE001
            log.warning("缠论监测计算失败 code=%s period=%s: %s", code, target_period, exc)
            klus_res, chan_res, prev_close_res = [], None, None
        chan_cache[cache_key] = (klus_res, chan_res, prev_close_res)
        return klus_res, chan_res, prev_close_res

    # user_id -> {code -> {"code", "name", "target_type", "events": [...]}}
    user_batches: dict[int, dict[str, dict[str, Any]]] = {}
    eval_context: dict[tuple[str, str], tuple[str, Any, Optional[float], Any, Any]] = {}
    chart_cache: dict[tuple[str, str], Optional[bytes]] = {}

    for sub in subs:
        code = sub["code"]
        name = sub["name"]
        user_id = int(sub["user_id"])
        target_type = sub["target_type"]
        pct_threshold = float(sub["pct_threshold"])
        sub_periods = set(sub.get("periods") or watch_store.DEFAULT_PERIODS)
        for period in active_periods:
            if period not in sub_periods:
                continue
            processed_codes.add(code)
            klus, chan, prev_close = _ensure_chan_entry(code, period, target_type)

            if chan is None or not klus:
                continue

            if should_sync:
                exp_bt = _expected_bar_time(period, dt)
                last_bt = _normalize_bar_time(klus[-1].time)
                if exp_bt and last_bt < exp_bt:
                    slot_dt = _slot_dt_for_period(dt, period) or dt
                    elapsed_sec = (dt - slot_dt).total_seconds()
                    is_active_target = (
                        last_bt.startswith(today_str)
                        or target_type == "index"
                        or exp_bt.endswith(("09:35:00", "09:45:00", "10:00:00", "10:30:00"))
                    )
                    if is_active_target and elapsed_sec < max(0.0, CHAN_WATCH_WINDOW_SECONDS - CHAN_WATCH_TICK_SECONDS):
                        deferred_periods.add(period)
                    log.warning(
                        "chan_watch 跳过过期 K 线计算 code=%s period=%s last_bar=%s expected=%s",
                        code,
                        period,
                        last_bt,
                        exp_bt,
                    )
                    continue

            sub_chan = None
            sub_kl_type = None
            if eval_supports_sub:
                kl_type = PERIOD_MAP.get(period)
                sub_kl_type = resolve_sub_level(kl_type) if kl_type is not None else None
                if sub_kl_type is not None:
                    sub_period = PERIOD_CANONICAL.get(sub_kl_type)
                    if sub_period:
                        _, sub_chan, _ = _ensure_chan_entry(code, sub_period, target_type)

            eval_kwargs: dict[str, Any] = {
                "code": code,
                "name": name,
                "target_type": target_type,
                "period": period,
                "klus": klus,
                "chan": chan,
                "prev_close": prev_close,
                "pct_threshold": pct_threshold,
            }
            if eval_supports_sub:
                eval_kwargs["sub_chan"] = sub_chan
                eval_kwargs["sub_kl_type"] = sub_kl_type

            events = analyzer.evaluate_events(**eval_kwargs)
            if not events:
                continue

            eval_context[(code, period)] = (name, chan, prev_close, sub_chan, sub_kl_type)

            for ev in events:
                ev.setdefault("period", period)
                total_events += 1
                is_new = True
                if not dry_run:
                    is_new = watch_store.record_alert_if_new(
                        user_id=user_id,
                        code=code,
                        period=period,
                        event_type=ev["event_type"],
                        event_key=ev["event_key"],
                        bar_time=ev["bar_time"],
                        summary=ev["summary"],
                    )
                if is_new:
                    u_map = user_batches.setdefault(user_id, {})
                    t_entry = u_map.setdefault(
                        code,
                        {
                            "code": code,
                            "name": name,
                            "target_type": target_type,
                            "events": [],
                        },
                    )
                    t_entry["events"].append(ev)

    screened_targets = 0
    passed_targets = 0
    filtered_targets = 0
    screener_status = "skipped"

    if not dry_run:
        hhmm = dt.strftime("%H:%M")
        # 跨用户按标的代码去重汇总本轮候选，仅调用一次 LLM 初筛（加载 intraday-trade-screener SKILL）
        unique_map: dict[str, dict[str, Any]] = {}
        seen_ev_keys: dict[str, set[str]] = {}
        for target_map in user_batches.values():
            for code, t_entry in target_map.items():
                agg = unique_map.setdefault(
                    code,
                    {
                        "code": code,
                        "name": t_entry["name"],
                        "target_type": t_entry["target_type"],
                        "events": [],
                    },
                )
                ek_set = seen_ev_keys.setdefault(code, set())
                for ev in t_entry.get("events") or []:
                    ek = str(ev.get("event_key") or "")
                    if not ek or ek not in ek_set:
                        if ek:
                            ek_set.add(ek)
                        agg["events"].append(ev)

        unique_candidates = list(unique_map.values())
        market_assessment: Optional[dict[str, Any]] = None
        approved_codes: Optional[set[str]] = None
        decisions_by_code: dict[str, dict[str, Any]] = {}
        if unique_candidates:
            screen_res = screener.screen_alert_targets(
                unique_candidates,
                now=dt,
                active_periods=active_periods,
                chan_cache=chan_cache,
            )
            screened_targets = len(unique_candidates)
            screener_status = str(screen_res.get("status") or "fallback")
            passed_targets = int(screen_res.get("passed_count") or 0)
            filtered_targets = int(screen_res.get("filtered_count") or 0)
            if screener_status == "ok":
                approved_codes = set(screen_res.get("approved_codes") or set())
                decisions_by_code = dict(screen_res.get("decisions_by_code") or {})
                market_assessment = screen_res.get("market_assessment")

        for uid, target_map in user_batches.items():
            if approved_codes is not None:
                targets = []
                for code, t_entry in target_map.items():
                    if code not in approved_codes:
                        continue
                    enriched = dict(t_entry)
                    if code in decisions_by_code:
                        enriched["llm_review"] = decisions_by_code[code]
                    targets.append(enriched)
            else:
                targets = list(target_map.values())
            if not targets:
                continue
            _, chunks = _format_consolidated_alerts(
                dt,
                active_periods,
                targets,
                market_assessment=market_assessment,
            )
            for chunk in chunks:
                chunk_images: list[dict[str, Any]] = []
                for c_code, c_period in chunk.get("chart_keys") or []:
                    ck = (c_code, c_period)
                    if ck not in chart_cache:
                        ctx = eval_context.get(ck)
                        kl_t = PERIOD_MAP.get(c_period)
                        if ctx is not None and kl_t is not None:
                            c_name, c_chan, c_pc, c_sub, c_sub_kl = ctx
                            try:
                                chart_cache[ck] = chart_renderer.render_chan_chart_png(
                                    code=c_code,
                                    name=c_name,
                                    period=c_period,
                                    chan=c_chan,
                                    kl_type=kl_t,
                                    sub_chan=c_sub,
                                    sub_kl_type=c_sub_kl,
                                    max_bars=100,
                                    show_pattern=(c_period in ("30m", "60m")),
                                    prev_close=c_pc,
                                )
                            except Exception as exc:  # noqa: BLE001
                                log.warning("生成监测K线图失败 code=%s period=%s: %s", c_code, c_period, exc)
                                chart_cache[ck] = None
                        else:
                            chart_cache[ck] = None
                    png_bytes = chart_cache.get(ck)
                    if png_bytes:
                        chunk_images.append(
                            {
                                "bytes": png_bytes,
                                "filename": f"{c_code}_{c_period}.png",
                            }
                        )
                msg_ctx: dict[str, Any] = {
                    "event_key": chunk["event_key"],
                    "periods": active_periods,
                    "targets": [t["code"] for t in targets],
                    "format": "markdown",
                }
                if chunk_images:
                    msg_ctx["images"] = chunk_images
                notifier.notify(
                    notifier.Message(
                        event_type="alert.triggered",
                        title=chunk["title"],
                        body=chunk["body"],
                        ref_type="chan_watch",
                        ref_id=f"batch:{hhmm}",
                        owner_user_id=uid,
                        context=msg_ctx,
                    )
                )
                messages_sent += 1
        for p in active_periods:
            if p not in deferred_periods:
                mark_slot_executed(p, dt)

    return {
        "periods": active_periods,
        "targets": len(processed_codes),
        "synced_jobs": synced_jobs,
        "synced_rows": synced_rows,
        "events": total_events,
        "messages_sent": messages_sent,
        "sent": total_events if dry_run else messages_sent,
        "screened_targets": screened_targets,
        "passed_targets": passed_targets,
        "filtered_targets": filtered_targets,
        "screener_status": screener_status,
    }


def _parse_hhmm(raw: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in str(raw).split(":", 1))
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except (TypeError, ValueError):
        pass
    return 15, 45


def is_eod_rest_due(now: Optional[datetime] = None) -> bool:
    """判定当前是否到点执行「收盘后其余股票 K 线同步」（每个交易日一次）。"""
    if not CHAN_WATCH_EOD_REST_ENABLED:
        return False
    dt = (now or _now_bj()).astimezone(_BEIJING_TZ)
    if dt.weekday() >= 5:
        return False
    today = dt.strftime("%Y-%m-%d")
    if _LAST_EOD_REST_DATE == today:
        return False
    hh, mm = _parse_hhmm(CHAN_WATCH_EOD_REST_AT)
    return (dt.hour, dt.minute) >= (hh, mm)


def _has_active_eod_ingest() -> bool:
    from ..tasks import task_store

    for kind in ("kl_ingest", "kl_ingest_eod_rest"):
        for status in ("queued", "running"):
            try:
                if task_store.list_runs(kind, status, 1):
                    return True
            except Exception:  # noqa: BLE001
                continue
    return False


def run_eod_rest_sync_if_due(now: Optional[datetime] = None) -> dict[str, Any]:
    """收盘后同步其余股票 K 线（及已监测标的的高级别/60m）；每交易日只跑一次。"""
    global _LAST_EOD_REST_DATE

    dt = (now or _now_bj()).astimezone(_BEIJING_TZ)
    if not is_eod_rest_due(dt):
        return {"ran": False, "reason": "not_due"}

    today = dt.strftime("%Y-%m-%d")
    from ..tasks import eod, task_manager

    if eod._has_succeeded_on_date("kl_ingest_eod_rest", today):
        _LAST_EOD_REST_DATE = today
        return {"ran": False, "reason": "already_succeeded"}

    if _has_active_eod_ingest():
        return {"ran": False, "reason": "active_ingest"}

    for uid in watch_store.list_active_owner_ids():
        watch_store.ensure_default_indices(uid)
    monitored = {
        s["code"] for s in watch_store.list_subscriptions(user_id=None, enabled_only=True)
    }

    try:
        run = task_manager.record(
            "kl_ingest_eod_rest",
            lambda rid: syncer.run_eod_rest_kl_ingest(rid, monitored_codes=monitored),
            {"target_date": today, "trigger": "chan_watch_eod"},
        )
        _LAST_EOD_REST_DATE = today
        return {"ran": True, "target_date": today, "run": run}
    except Exception as exc:  # noqa: BLE001
        log.exception("收盘后其余股票 K 线同步失败: %s", exc)
        eod._notify_failure("kl_ingest_eod_rest", exc)
        return {"ran": False, "reason": "failed", "error": str(exc)}


def _trigger_post_eod_rest_bsp_push(target_date: Optional[str]) -> Optional[dict[str, Any]]:
    """全级别 K 线同步完成后触发高分买点汇总推送（失败只记日志）。"""
    try:
        from ..tasks import watchdog as watchdog_mod

        return watchdog_mod.run_bsp_eod_push(
            target_date,
            trigger="kl_ingest_eod_rest",
            ensure_bsp=True,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("收盘全级别同步后触发高分买点推送失败: %s", exc)
        return {"status": "error", "error": str(exc)}


async def watch_loop() -> None:
    """盘中缠论走势监测后台常驻循环（由 watchdog 托管）。"""
    log.info("chan_watch 后台循环已启动（tick=%ss）", CHAN_WATCH_TICK_SECONDS)
    while True:
        try:
            due = due_periods()
            if due:
                res = await asyncio.to_thread(run_once, due)
                log.info(
                    "chan_watch 完成一轮扫描 periods=%s targets=%s synced=%s/%s events=%s screened=%s filtered=%s sent=%s",
                    res["periods"],
                    res["targets"],
                    res.get("synced_jobs", 0),
                    res.get("synced_rows", 0),
                    res["events"],
                    res.get("screened_targets", 0),
                    res.get("filtered_targets", 0),
                    res["sent"],
                )
            elif is_eod_rest_due():
                eod_res = await asyncio.to_thread(run_eod_rest_sync_if_due)
                if eod_res.get("ran"):
                    log.info("chan_watch 收盘其余股票同步完成: %s", eod_res.get("target_date"))
                    push_res = await asyncio.to_thread(
                        _trigger_post_eod_rest_bsp_push,
                        eod_res.get("target_date"),
                    )
                    log.info("chan_watch 触发全级别高分买点推送结果: %s", push_res)
        except asyncio.CancelledError:
            log.info("chan_watch 循环收到取消信号，准备退出")
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("chan_watch 调度异常: %s", exc)
        await asyncio.sleep(CHAN_WATCH_TICK_SECONDS)
