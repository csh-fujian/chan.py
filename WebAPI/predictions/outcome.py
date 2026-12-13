"""预测 T+N 结果评估（Phase 3 Task 3.2）。

**复用** ``signals/outcome.py`` 的纯函数 :func:`evaluate_signal`，因此 T+N 口径
完全继承（不重复实现、不改那个模块）：

- 入场日 = 日线中 ``date`` 严格大于预测 ``trade_date`` 的第一根，入场价取
  ``open``（绝不用预测当天的收盘）；
- 第 N 期评估日 = 入场日之后的第 N 根，bar 不足则不产出该期；
- 超额收益对 ``sh.000001``（入场日 ``open`` → 评估日 ``close``）；
- 一字板（``open == high == low`` 且相对前收涨跌绝对值 ≥ 9.5%）整条预测的
  全部周期记 ``status="unfillable"``，收益类字段为 ``None``；
- 周期 ``(1, 3, 5, 10)``；``payload.stop/target`` 缺失时命中类字段为
  ``None``（**仍可评估收益**，不算不可评估）。

与 ``signal_outcome`` 的差异只在「入参适配 + 落库」：``prediction_event``
与 ``signal_event`` 是两套 SERIAL id，评估结果写独立的 ``prediction_outcome``
表，外键列名改为 ``prediction_event_id``。
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, timedelta

from ..signals import kl_reader, outcome
from . import prediction_store
from .kinds import PREDICTION_KINDS

log = logging.getLogger("predictions.outcome")

HORIZONS = outcome.HORIZONS
DEFAULT_BENCHMARK = outcome.DEFAULT_BENCHMARK

# 与 ``signals/outcome.py`` 同一口径的分页/预算参数（预算读 outcome 模块的
# 公共常量，保持单一 env 开关 ``OUTCOME_EVAL_BUDGET_SECONDS``）。
_BATCH_SIZE = 200
_LOOKBACK_DAYS = 60
_RECENT_DAYS = 30
_STOCK_CODE_RE = re.compile(r"^(?:sh|sz|bj)\.\d{6}$")


def to_outcome_event(pred: dict) -> dict | None:
    """把一行 ``prediction_event`` 转成 ``evaluate_signal`` 能吃的形态。

    不可评估时返回 ``None``（调用方记 debug 日志、**不算失败**）：

    1. ``kind`` 不在 ``PREDICTION_KINDS`` 或 ``evaluable`` 为假（市场级/板块级）；
    2. ``target_type != "stock"`` 或 ``target_key`` 不是个股代码（如 ``cn``、
       板块码）。

    ``payload`` 缺 ``stop``/``target`` **不算**不可评估——收益仍可算，只是
    ``hit_stop``/``hit_target``/``first_hit`` 恒为 ``None``。``payload`` 优先取
    行上的 ``payload`` 键（Phase 5 落库形态），否则回退到
    ``evidence_json["payload"]``（当前表结构没有独立 payload 列）。

    输出的 ``id`` 仍是 ``prediction_event.id``；``time_key`` 取 ``trade_date``，
    ``code`` 取 ``target_key``，``direction`` 缺省为 ``"buy"``（个股预测默认
    看多，payload 可覆盖）。
    """
    kind = str(pred.get("kind") or "")
    meta = PREDICTION_KINDS.get(kind)
    if not meta or not meta.get("evaluable"):
        log.debug(
            "预测不可评估（kind）: id=%s kind=%s", pred.get("id"), kind
        )
        return None

    target_type = str(pred.get("target_type") or meta.get("target_type") or "")
    code = str(pred.get("target_key") or "")
    if target_type != "stock" or not _STOCK_CODE_RE.match(code):
        log.debug(
            "预测不可评估（target）: id=%s target_type=%s target_key=%s",
            pred.get("id"),
            target_type,
            code,
        )
        return None

    if pred.get("id") is None:
        log.debug("预测不可评估（无 id）: kind=%s target_key=%s", kind, code)
        return None

    payload = pred.get("payload")
    if not isinstance(payload, dict):
        evidence = pred.get("evidence_json")
        nested = evidence.get("payload") if isinstance(evidence, dict) else None
        payload = nested if isinstance(nested, dict) else {}

    raw_direction = payload.get("direction") or pred.get("direction")
    if raw_direction is None:
        # bsp_boost 天然含买/卖两侧；缺 direction 时按 buy 评估会把卖点当成
        # 多头，direction_correct / 最大有利不利 / 止损目标全部反向。
        # 宁可判为「不可评估」，也不静默按 buy 算（第二轮 review 3.2 M3）。
        if kind == "bsp_boost":
            log.warning(
                "bsp_boost 缺少 direction，跳过评估（避免按 buy 反向）: id=%s",
                pred.get("id"),
            )
            return None
        raw_direction = "buy"
    direction = str(raw_direction).lower()

    return {
        "id": pred["id"],
        "time_key": str(pred.get("trade_date") or "")[:10],
        "code": code,
        "direction": direction,
        "payload": payload,
    }


def _lookback_start(today: str) -> str:
    try:
        current = date.fromisoformat(str(today)[:10])
    except (TypeError, ValueError):
        current = date.today()
    return (current - timedelta(days=_LOOKBACK_DAYS)).isoformat()


def _shift_days(day: str, days: int) -> str:
    try:
        return (date.fromisoformat(str(day)[:10]) + timedelta(days=days)).isoformat()
    except (TypeError, ValueError):
        return ""


def _event_start(trade_date: str, lookback: str) -> str:
    """单只股票的读取起点（多读 10 天用于取入场前收盘价判定一字板）。"""
    if not trade_date:
        return lookback
    earlier = _shift_days(trade_date, -10)
    return min(lookback, earlier) if earlier else lookback


def _read_bars(
    code: str, start: str, end: str, cache: dict[tuple[str, str], list[dict]]
) -> list[dict]:
    """按 ``(code, start)`` 缓存日线：同一代码的 2000 条预测只读一次。"""
    key = (code, start)
    if key not in cache:
        bars = kl_reader.daily_bars(code, start=start, end=end) or []
        if end:
            bars = [bar for bar in bars if str(bar.get("date") or "") <= end]
        cache[key] = bars
    return cache[key]


def _evaluate_events(
    events: list[dict],
    *,
    attempted: set[int],
    result: dict,
    bars_cache: dict[tuple[str, str], list[dict]],
    lookback: str,
    end: str,
    cutoff: str | None = None,
) -> None:
    """评估一页到期预测（日线/结果批共用外层缓存与计数）。

    ``cutoff`` 仅用于近期阶段：早于该日期的行留给历史阶段（不记入
    ``attempted``），避免近期批次顺带吃掉历史行后让 keyset 跳过它们。
    """
    batch: list[dict] = []
    for pred in events:
        try:
            event = to_outcome_event(pred)
        except Exception as e:  # 单行适配失败不拖垮整批
            log.warning(
                "预测适配失败 id=%s: %s: %s",
                pred.get("id"),
                type(e).__name__,
                e,
            )
            continue
        if event is None:
            continue
        event_id = event["id"]
        if event_id in attempted:
            continue
        if cutoff is not None and str(event["time_key"] or "")[:10] < cutoff:
            continue
        attempted.add(event_id)
        batch.append(event)
    if not batch:
        return

    trade_dates = [event["time_key"] for event in batch]
    benchmark_start = min([lookback] + [day for day in trade_dates if day])
    index_bars = _read_bars(DEFAULT_BENCHMARK, benchmark_start, end, bars_cache)

    batch_rows: list[dict] = []
    for event, trade_date in zip(batch, trade_dates):
        event_id = event["id"]
        try:
            bars = _read_bars(
                event["code"],
                _event_start(trade_date, lookback),
                end,
                bars_cache,
            )
            if not bars:
                result["failed"].append(event_id)
                continue
            rows = outcome.evaluate_signal(event, bars, index_bars)
        except Exception as e:  # 单事件失败不拖垮整批
            log.warning(
                "预测结果评估失败 event=%s: %s: %s",
                event_id,
                type(e).__name__,
                e,
            )
            result["failed"].append(event_id)
            continue

        if not rows:
            result["pending"] += 1
            continue

        for row in rows:
            # 纯函数按 signal_event 命名返回，落 prediction_outcome 前改名。
            row["prediction_event_id"] = row.pop("signal_event_id")
        batch_rows.extend(rows)
        result["evaluated"] += 1
        if len(batch_rows) >= _BATCH_SIZE:
            prediction_store.upsert_outcomes(batch_rows)
            batch_rows = []

    if batch_rows:
        prediction_store.upsert_outcomes(batch_rows)


def evaluate_due(today: str) -> dict:
    """评估所有到期的可评估个股预测（近期 + 历史两阶段）。

    与 ``signals.outcome.evaluate_due`` 同一调度语义，避免「只缺未来周期」
    的近期预测占满每一批、历史预测永远轮不到：

    - **近期**：``trade_date >= today - 30 天``，最多一批 2000 条；
    - **历史**：``left(trade_date, 10) < today - 30 天``，按 ``id ASC`` keyset
      分页（``after_id``），每批 2000 条，直到到期集清空或
      ``OUTCOME_EVAL_BUDGET_SECONDS`` 墙钟预算耗尽。

    已尝试过的事件本轮不重试；日线按 ``(code, start)`` 每轮缓存；单事件
    失败只记录、不中断整批。PG 不可用时 ``events_due_for_eval`` 返回空，
    本函数返回零计数且不抛异常（失败开放）。
    """
    started = time.monotonic()
    result: dict = {"evaluated": 0, "pending": 0, "failed": []}
    lookback = _lookback_start(today)
    end = str(today or "")[:10]
    cutoff = _shift_days(end, -_RECENT_DAYS) or lookback
    attempted: set[int] = set()
    bars_cache: dict[tuple[str, str], list[dict]] = {}
    budget = outcome.OUTCOME_EVAL_BUDGET_SECONDS

    # Phase A：近期最多一批（无 before_date → trade_date DESC 最新优先）。
    if time.monotonic() - started < budget:
        _evaluate_events(
            prediction_store.events_due_for_eval(limit=2000),
            attempted=attempted,
            result=result,
            bars_cache=bars_cache,
            lookback=lookback,
            end=end,
            cutoff=cutoff,
        )
    else:
        log.warning(
            "预测结果评估达到时间预算 %ss，剩余到期预测留待下次", budget
        )

    # Phase B：历史 keyset 分页（before_date 隐含 id ASC），直到空页/预算。
    last_id = 0
    while True:
        if time.monotonic() - started >= budget:
            log.warning(
                "预测结果评估达到时间预算 %ss，剩余到期预测留待下次", budget
            )
            break
        page = prediction_store.events_due_for_eval(
            before_date=cutoff, after_id=last_id, limit=2000
        )
        if not page:
            break
        ids = [int(pred["id"]) for pred in page if pred.get("id") is not None]
        if not ids:
            break
        last_id = max(ids)
        _evaluate_events(
            page,
            attempted=attempted,
            result=result,
            bars_cache=bars_cache,
            lookback=lookback,
            end=end,
        )

    return result
