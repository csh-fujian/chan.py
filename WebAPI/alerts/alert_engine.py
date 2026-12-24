# ruff: noqa: BLE001
"""预警引擎：事件驱动 + 盘中定时 + 日终评估（design §7 / Task 9）。

三条触发路径共用同一套动作（``_emit``）：

1. **事件驱动** ``on_new_events``：新信号事件匹配启用的 ``*_new`` 规则；
2. **盘中定时** ``run_quote_rules``：实时行情 + 近 60 根日线评估行情类规则；
3. **日终** ``run_eod``：用 DuckDB 最新日线充当当日行情评估行情类规则，
   并按最新收盘评估 ``monitor_pnl`` 监控浮亏。

触发动作固定为「先写 ``alert_trigger``，写入成功才发通知」——``dedup_key``
冲突时 ``record_trigger`` 返回 ``None``，因此不会重复通知。抑制规则
（冷却 / 当日上限）在写库前执行，见 ``_should_fire``。

所有外部 IO 失败都按「跳过/失败计数」处理，不让单条规则或单只股票拖垮整轮。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, time

from ..notify import Message, notify
from ..signals.kl_reader import daily_bars
from . import alert_store, indicators
from .indicators import evaluate_crossing, evaluate_quote_rule
from .quotes import fetch_quotes

log = logging.getLogger("alerts.engine")

# 规则后缀 → 事件类别（``bsp_new`` ↔ ``kind == "bsp"``）。
_SIGNAL_KINDS = {
    "bsp_new": "bsp",
    "pattern_new": "pattern",
    "strategy_new": "strategy",
}
_KIND_LABELS = {"bsp": "买卖点", "pattern": "形态", "strategy": "策略"}

_QUOTE_TYPES = tuple(indicators.QUOTE_RULES)
_MONITOR_TYPE = "monitor_pnl"

# 通知正文上限（Markdown 片段，避免超长消息被渠道截断）。
_BODY_LIMIT = 600
# 盘中/日终评估使用的日线根数。
_HISTORY_BARS = 60

# ---- 盘中行情规则调度（app._alert_quote_loop 使用）----
# ALERT_QUOTE_ENABLED=0/false/off/no 关闭盘中定时（回滚手段：关调度即可）；
# ALERT_QUOTE_SECONDS 为 tick 间隔（默认 60 秒，只在 A 股交易时段真正评估）。
ALERT_QUOTE_ENABLED = os.environ.get(
    "ALERT_QUOTE_ENABLED", "1"
).strip().lower() not in ("0", "false", "off", "no")
try:
    ALERT_QUOTE_SECONDS = max(
        1, int(os.environ.get("ALERT_QUOTE_SECONDS", "60"))
    )
except ValueError:
    ALERT_QUOTE_SECONDS = 60

# A 股连续竞价时段（本地时间，周一至周五；首尾均含）。
_TRADING_SESSIONS = (
    (time(9, 30), time(11, 30)),
    (time(13, 0), time(15, 0)),
)


# ---------------------------------------------------------------- 交易时段


def in_trading_hours(now: datetime | None = None) -> bool:
    """是否处于 A 股交易时段（周一至周五 09:30–11:30 / 13:00–15:00）。

    比较时抹掉微秒：11:30:00.001 / 15:00:00.001 仍按文档的闭区间时段处理。
    """
    now = _now(now)
    if now.weekday() >= 5:
        return False
    current = now.time().replace(microsecond=0)
    return any(start <= current <= end for start, end in _TRADING_SESSIONS)


# ---------------------------------------------------------------- 基础辅助


def _now(value: datetime | None = None) -> datetime:
    return value if value is not None else datetime.now()


def _now_ms(now: datetime) -> int:
    return int(now.timestamp() * 1000)


def _start_of_day_ms(now: datetime) -> int:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return _now_ms(start)


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _rule_codes(rule: dict) -> list[str]:
    """行情类规则的股票列表（``codes`` 为空回退到单只 ``code``）。"""
    codes = [str(c) for c in (rule.get("codes") or []) if c]
    if not codes and rule.get("code"):
        codes = [str(rule["code"])]
    return list(dict.fromkeys(codes))


def _unique_codes(rules: list[dict]) -> list[str]:
    codes: list[str] = []
    seen: set[str] = set()
    for rule in rules:
        for code in _rule_codes(rule):
            if code and code not in seen:
                seen.add(code)
                codes.append(code)
    return codes


def _history_bars(code: str, today: str, limit: int = _HISTORY_BARS) -> list[dict]:
    """近 ``limit`` 根日线并剔除当日（当日价格由 ``quote`` 提供）。"""
    bars = daily_bars(code) or []
    return [
        bar
        for bar in bars[-limit:]
        if str(bar.get("date") or "")[:10] != today
    ]


# ---------------------------------------------------------------- 抑制


def _should_fire(rule: dict, code: str, now: datetime) -> bool:
    """冷却期与当日上限都放行才触发（0 表示不限）。"""
    cooldown = _to_int(rule.get("cooldown_minutes"))
    last_ms = _to_float(rule.get("last_triggered_at"))
    if (
        cooldown > 0
        and last_ms is not None
        and _now_ms(now) - last_ms < cooldown * 60_000
    ):
        return False

    cap = _to_int(rule.get("max_triggers_per_day"))
    if cap > 0:
        rule_id = rule.get("id")
        if rule_id is None:
            return True
        count = alert_store.count_triggers_since(
            rule_id, _start_of_day_ms(now)
        )
        if count >= cap:
            return False
    return True


# ---------------------------------------------------------------- 触发动作


def _price_text(value) -> str:
    number = _to_float(value)
    return f"{number:.2f}" if number is not None else "—"


def _truncate(text: str, limit: int = _BODY_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _message(
    rule: dict, code: str, reason: str, snapshot: dict
) -> tuple[str, str]:
    """组装通知标题/正文（含代码、规则名、条件、触发原因与现价）。"""
    name = str(rule.get("name") or rule.get("rule_type") or "预警规则")
    condition = str(
        rule.get("condition")
        or alert_store.build_condition(
            str(rule.get("rule_type") or ""), rule.get("params") or {}
        )
    )
    title = _truncate(f"预警触发：{code} {name}", 120)
    body = (
        f"**{name}**\n\n"
        f"- 代码：{code}\n"
        f"- 条件：{condition}\n"
        f"- 触发：{reason}\n"
        f"- 现价：{_price_text(snapshot.get('price'))}\n"
    )
    return title, _truncate(body)


def _emit(
    rule: dict,
    code: str,
    now: datetime,
    reason: str,
    snapshot: dict,
    dedup_key: str,
) -> dict | None:
    """抑制 → 写触发记录 → 发送通知；去重冲突返回 ``None`` 且不通知。"""
    if not _should_fire(rule, code, now):
        return None

    title, body = _message(rule, code, reason, snapshot)
    trigger = alert_store.record_trigger(
        rule, code, snapshot, body, dedup_key
    )
    if trigger is None:
        # dedup_key 已存在（或存储不可用）：绝不重复通知。
        return None

    # 本批后续事件/代码遵守刚更新的冷却状态（无需回读数据库）。
    triggered_at = trigger.get("triggered_at")
    if triggered_at is not None:
        rule["last_triggered_at"] = triggered_at

    try:
        notify(
            Message(
                event_type="alert.triggered",
                title=title,
                body=body,
                ref_type="alert_rule",
                ref_id=rule.get("id"),
                owner_user_id=rule.get("owner_user_id"),
                context={"dedup_key": dedup_key, "format": "markdown"},
            )
        )
    except Exception as e:  # notify 契约不抛出；仅兜底消息构造/渠道异常
        log.warning("发送预警通知失败 %s: %s", dedup_key, type(e).__name__)
    return trigger


# ---------------------------------------------------------------- 事件驱动


def _event_types(params: dict) -> list[str]:
    raw = params.get("types")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple, set)):
        return [str(item) for item in raw if item]
    return []


def _event_reason(kind: str, event: dict) -> str:
    label = _KIND_LABELS.get(kind, kind)
    sig_type = str(event.get("type", "") or "").strip()
    payload = event.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    entry_note = ""
    if kind == "bsp":
        if payload.get("entry_point"):
            sig_type = f"{sig_type}·介" if sig_type else "介"
            method = payload.get("entry_method")
            method_cn = (
                "区间套递归"
                if method == "qjt"
                else "辅助确认"
                if method == "aux"
                else "介入候选"
            )
            entry_note = f"，介：{method_cn}"
        elif "entry_point" in payload:
            entry_note = "，区间套「介」：无"
    reason = f"{label}新信号 {sig_type}".strip()
    score = _to_float(event.get("grade_score"))
    meta_parts: list[str] = []
    if score is not None:
        meta_parts.append(f"评分 {score:g}分")
    if entry_note:
        meta_parts.append(entry_note.lstrip("，"))
    if meta_parts:
        reason += f"（{'｜'.join(meta_parts)}）"
    return reason


def _event_snapshot(event: dict) -> dict:
    payload = event.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    return {
        "event_id": event.get("id"),
        "kind": event.get("kind"),
        "code": event.get("code"),
        "type": event.get("type"),
        "direction": event.get("direction"),
        "time_key": event.get("time_key"),
        "grade_score": event.get("grade_score"),
        "price": payload.get("price"),
        "stop": payload.get("stop"),
        "target": payload.get("target"),
        "dedup_key": event.get("dedup_key"),
    }


def on_new_events(events: list[dict]) -> list[dict]:
    """把新信号事件匹配到启用的信号类规则，返回本次触发记录。"""
    events = [e for e in (events or []) if isinstance(e, dict)]
    if not events:
        return []
    rules = alert_store.list_enabled_rules(tuple(_SIGNAL_KINDS))
    if not rules:
        return []

    now = datetime.now()
    triggered: list[dict] = []
    for rule in rules:
        kind = _SIGNAL_KINDS.get(str(rule.get("rule_type") or ""))
        if not kind:
            continue
        try:
            params = rule.get("params")
            params = params if isinstance(params, dict) else {}
            types = _event_types(params)
            min_score = _to_float(params.get("min_score"))
            codes = [str(c) for c in (rule.get("codes") or []) if c]
            rule_id = rule.get("id")

            for event in events:
                if event.get("kind") != kind:
                    continue
                code = str(event.get("code") or "")
                if codes and code not in codes:
                    continue
                if types and str(event.get("type") or "") not in types:
                    continue
                if min_score is not None:
                    score = _to_float(event.get("grade_score"))
                    if score is None or score < min_score:
                        continue

                reason = _event_reason(kind, event)
                row = _emit(
                    rule,
                    code,
                    now,
                    reason,
                    _event_snapshot(event),
                    f"{rule_id}:{event.get('id')}",
                )
                if row is not None:
                    triggered.append(row)
        except Exception as e:
            log.warning(
                "预警规则事件评估失败 rule=%s: %s: %s",
                rule.get("id"),
                type(e).__name__,
                e,
            )
    return triggered


# ---------------------------------------------------------------- 行情类


# 需要历史日线的行情规则（穿越类与纯阈值类只用现价，无需读日线）。
_NEEDS_HISTORY_TYPES = frozenset(
    {"volume_ratio", "ma_cross", "macd_cross", "rsi_threshold"}
)


def _evaluate_quote_rules(
    rules: list[dict],
    quotes: dict[str, dict],
    histories: dict[str, list[dict]],
    now: datetime,
) -> dict:
    """逐规则/代码判定行情规则；单规则异常只记 ``failed``。"""
    result: dict = {
        "evaluated": 0,
        "triggered": [],
        "skipped": 0,
        "failed": 0,
    }
    minute_key = f"{now:%Y%m%d%H%M}"

    for rule in rules:
        rule_id = rule.get("id")
        try:
            params = rule.get("params")
            params = params if isinstance(params, dict) else {}
            rule_type = str(rule.get("rule_type") or "")
            for code in _rule_codes(rule):
                quote = quotes.get(code)
                if quote is None:
                    result["skipped"] += 1
                    continue

                if indicators.is_cross_rule(rule_type):
                    surface = evaluate_crossing(rule_type, params, quote)
                    if surface is None:
                        # 现价缺失/≤0 或阈值非法：跳过，不改变持久化状态。
                        result["skipped"] += 1
                        continue
                    _crossed_now, side, _note = surface
                    price = _to_float(quote.get("price"))
                    observed = alert_store.record_rule_observation(
                        rule_id, code, price, side
                    )
                    if observed is None:
                        # 状态存储不可用：本轮不判定，避免无状态重复或漏发。
                        result["skipped"] += 1
                        continue
                    result["evaluated"] += 1
                    if observed.get("baseline"):
                        # 首次观察只建立基线，不触发。
                        continue
                    outcome = evaluate_crossing(
                        rule_type,
                        params,
                        quote,
                        observed.get("prev_side"),
                        observed.get("prev_price"),
                    )
                    if outcome is None:
                        result["skipped"] += 1
                        continue
                    crossed, _side, reason = outcome
                    if not crossed:
                        continue
                    snapshot = dict(quote)
                    snapshot["reason"] = reason
                    snapshot["prev_side"] = observed.get("prev_side")
                    snapshot["prev_price"] = observed.get("prev_price")
                    row = _emit(
                        rule,
                        code,
                        now,
                        reason,
                        snapshot,
                        f"{rule_id}:{code}:{minute_key}",
                    )
                    if row is not None:
                        result["triggered"].append(row)
                    continue

                result["evaluated"] += 1
                outcome = evaluate_quote_rule(
                    rule_type, params, quote, histories.get(code) or []
                )
                if outcome is None:
                    # 行情/历史不足：算跳过，不算失败。
                    result["skipped"] += 1
                    continue

                matched, reason = outcome
                if not matched:
                    continue

                snapshot = dict(quote)
                snapshot["reason"] = reason
                row = _emit(
                    rule,
                    code,
                    now,
                    reason,
                    snapshot,
                    f"{rule_id}:{code}:{minute_key}",
                )
                if row is not None:
                    result["triggered"].append(row)
        except Exception as e:
            result["failed"] += 1
            log.warning(
                "预警规则行情评估失败 rule=%s: %s: %s",
                rule_id,
                type(e).__name__,
                e,
            )
    return result


def run_quote_rules(now: datetime | None = None) -> dict:
    """盘中评估：实时行情 + 剔除当日的近 60 根日线（仅需要历史的规则才读）。"""
    now = _now(now)
    rules = alert_store.list_enabled_rules(_QUOTE_TYPES)
    if not rules:
        return {"evaluated": 0, "triggered": [], "skipped": 0, "failed": 0}

    quotes = fetch_quotes(_unique_codes(rules))
    today = f"{now:%Y-%m-%d}"
    history_codes = {
        code
        for rule in rules
        if str(rule.get("rule_type") or "") in _NEEDS_HISTORY_TYPES
        for code in _rule_codes(rule)
    }
    # 只对有行情且规则需要历史日线的代码读日线，避免穿越/阈值规则的多余 IO。
    histories = {
        code: _history_bars(code, today)
        for code in quotes
        if code in history_codes
    }
    return _evaluate_quote_rules(rules, quotes, histories, now)


# ---------------------------------------------------------------- 日终


def _list_monitoring() -> list[dict]:
    """``monitor.status='monitoring'`` 的记录（``_get_pg_conn`` 便于测试替换）。"""
    conn = alert_store._get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, code, entry_price FROM monitor "
                "WHERE status = 'monitoring' ORDER BY id"
            )
            return [
                {"id": row[0], "code": row[1], "entry_price": row[2]}
                for row in cur.fetchall()
            ]
    except Exception as e:
        log.warning("读取监控记录失败（按空处理）: %s", type(e).__name__)
        return []
    finally:
        conn.close()


def _eod_quotes(codes: list[str]) -> tuple[dict, dict, dict]:
    """用最新日线构造行情：``price=close``、``pre_close=前收``、``volume=当日量``。"""
    quotes: dict[str, dict] = {}
    histories: dict[str, list[dict]] = {}
    dates: dict[str, str] = {}
    for code in codes:
        bars = daily_bars(code) or []
        if not bars:
            continue
        latest = bars[-1]
        previous = bars[-2] if len(bars) > 1 else None
        quotes[code] = {
            "code": code,
            "price": _to_float(latest.get("close")),
            "pre_close": _to_float(previous.get("close")) if previous else None,
            "open": _to_float(latest.get("open")),
            "high": _to_float(latest.get("high")),
            "low": _to_float(latest.get("low")),
            "volume": _to_float(latest.get("volume")),
        }
        histories[code] = bars[:-1][-_HISTORY_BARS:]
        dates[code] = str(latest.get("date") or "")[:10]
    return quotes, histories, dates


def _run_monitor_pnl(
    rules: list[dict],
    monitors: list[dict],
    quotes: dict[str, dict],
    dates: dict[str, str],
    now: datetime,
) -> dict:
    """多头浮亏监控：``(close / entry_price - 1) * 100 <= -abs(threshold)``。"""
    result: dict = {
        "evaluated": 0,
        "triggered": [],
        "skipped": 0,
        "failed": 0,
    }
    for rule in rules:
        rule_id = rule.get("id")
        try:
            params = rule.get("params")
            params = params if isinstance(params, dict) else {}
            threshold = _to_float(params.get("threshold"))
            if threshold is None:
                continue
            limit = abs(threshold)
            codes = [str(c) for c in (rule.get("codes") or []) if c]

            for monitor in monitors:
                code = str(monitor.get("code") or "")
                if codes and code not in codes:
                    continue

                result["evaluated"] += 1
                quote = quotes.get(code) or {}
                close = _to_float(quote.get("price"))
                entry = _to_float(monitor.get("entry_price"))
                if close is None or not entry:
                    # 无收盘价（或入场价异常）：跳过，不触发。
                    result["skipped"] += 1
                    continue

                pnl_pct = (close / entry - 1.0) * 100.0
                if pnl_pct > -limit:
                    continue

                monitor_id = monitor.get("id")
                day = dates.get(code) or f"{now:%Y-%m-%d}"
                reason = f"浮动盈亏 {pnl_pct:+.2f}% ≤ -{limit:g}%"
                snapshot = {
                    "monitor_id": monitor_id,
                    "code": code,
                    "entry_price": entry,
                    "price": close,
                    "pnl_pct": round(pnl_pct, 4),
                    "threshold": -limit,
                    "date": day,
                }
                row = _emit(
                    rule,
                    code,
                    now,
                    reason,
                    snapshot,
                    f"{rule_id}:monitor:{monitor_id}:{day}",
                )
                if row is not None:
                    result["triggered"].append(row)
        except Exception as e:
            result["failed"] += 1
            log.warning(
                "监控盈亏评估失败 rule=%s: %s: %s",
                rule_id,
                type(e).__name__,
                e,
            )
    return result


def run_eod(now: datetime | None = None) -> dict:
    """日终评估：DuckDB 最新日线当作当日行情，并评估监控浮亏。"""
    now = _now(now)
    quote_rules = alert_store.list_enabled_rules(_QUOTE_TYPES)
    monitor_rules = alert_store.list_enabled_rules((_MONITOR_TYPE,))
    monitors = _list_monitoring() if monitor_rules else []

    codes = _unique_codes(quote_rules)
    for monitor in monitors:
        code = str(monitor.get("code") or "")
        if code and code not in codes:
            codes.append(code)

    quotes, histories, dates = _eod_quotes(codes)
    result = _evaluate_quote_rules(quote_rules, quotes, histories, now)
    pnl = _run_monitor_pnl(monitor_rules, monitors, quotes, dates, now)

    result["evaluated"] += pnl["evaluated"]
    result["skipped"] += pnl["skipped"]
    result["failed"] += pnl["failed"]
    result["triggered"].extend(pnl["triggered"])
    return result


# ---------------------------------------------------------------- 试算


def test_rule(rule_id, now: datetime | None = None) -> dict:
    """用实时行情/历史试算一次；**不写触发记录、不发通知**。"""
    now = _now(now)
    rule = alert_store.get_rule(rule_id)
    if not rule:
        return {"triggered": False, "reason": "规则不存在", "quote": None}

    rule_type = str(rule.get("rule_type") or "")
    if rule_type in _SIGNAL_KINDS:
        return {
            "triggered": False,
            "reason": "信号类规则由事件驱动，无法单次试算",
            "quote": None,
        }
    if rule_type == _MONITOR_TYPE:
        return {
            "triggered": False,
            "reason": "监控盈亏规则由日终评估，无法单次试算",
            "quote": None,
        }

    codes = _rule_codes(rule)
    if not codes:
        return {
            "triggered": False,
            "reason": "规则未配置股票代码",
            "quote": None,
        }

    quotes = fetch_quotes(codes)
    today = f"{now:%Y-%m-%d}"
    params = rule.get("params")
    params = params if isinstance(params, dict) else {}
    first_reason: str | None = None
    first_quote: dict | None = None
    multiple = len(codes) > 1
    is_cross = indicators.is_cross_rule(rule_type)

    for code in codes:
        quote = quotes.get(code)
        if quote is None:
            if first_reason is None:
                first_reason = f"{code} 无实时行情"
            continue
        if first_quote is None:
            first_quote = quote

        if is_cross:
            # 只读试算：读取已持久化的观察侧，假设本次行情会否穿越，绝不写状态。
            state = alert_store.get_rule_state(rule_id, code)
            if state is None:
                if first_reason is None:
                    first_reason = f"{code} 尚无观察基线，首次行情只建立基线、不触发"
                continue
            outcome = evaluate_crossing(
                rule_type,
                params,
                quote,
                state.get("last_side"),
                state.get("last_price"),
            )
            if outcome is None:
                if first_reason is None:
                    first_reason = f"{code} 行情或阈值无效，无法判定"
                continue
            triggered, _side, reason = outcome
            if triggered:
                return {"triggered": True, "reason": reason, "quote": quote}
            if first_reason is None:
                first_reason = f"{code}：{reason}" if multiple else reason
            continue

        outcome = evaluate_quote_rule(
            rule_type, params, quote, _history_bars(code, today)
        )
        if outcome is None:
            if first_reason is None:
                first_reason = f"{code} 历史数据不足，无法判定"
            continue

        triggered, reason = outcome
        if triggered:
            return {"triggered": True, "reason": reason, "quote": quote}
        if first_reason is None:
            first_reason = f"{code}：{reason}" if multiple else reason

    return {
        "triggered": False,
        "reason": first_reason or "无可用行情",
        "quote": first_quote,
    }


__all__ = [
    "in_trading_hours",
    "on_new_events",
    "run_eod",
    "run_quote_rules",
    "test_rule",
]
