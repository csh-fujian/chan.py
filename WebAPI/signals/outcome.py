"""信号 T+N 结果评估（Spec D5）。

口径（与设计文档一致，避免前视）：

- 入场日 = 日线中 ``date`` 严格大于信号 ``time_key`` 日期部分的第一根；入场价
  取该根 ``open``（因此绝不用信号当天的收盘）。
- 第 N 期评估日 = 入场日之后的第 N 根（入场根不算 N=1）；不足则该期不产出。
- ``return_pct = (eval_close / entry_open - 1) * 100``；基准用同一入场日
  ``open`` 与评估日 ``close``（默认上证指数 ``sh.000001``）。
- 多头的有利/不利幅度取窗口内最高 ``high`` / 最低 ``low``，空头对调；窗口为
  入场根到评估根（含两端）。
- 止损/目标来自 ``payload["stop"]`` / ``payload["target"]``；缺失时命中字段为
  ``None`` 而非 ``False``。同一根同时命中时记 ``"stop"``。
- 一字板（``open == high == low`` 且相对前收涨跌绝对值 ≥ 9.5%）无法成交：
  该信号全部周期写入 ``status="unfillable"``，收益类字段为 ``None``。
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date, timedelta

from . import kl_reader, signal_store

log = logging.getLogger("signals.outcome")

HORIZONS = (1, 3, 5, 10)
DEFAULT_BENCHMARK = "sh.000001"

# 单次 evaluate_due 的墙钟预算（秒）：分批评估时避免一次占满日终链路。
try:
    OUTCOME_EVAL_BUDGET_SECONDS = max(
        1, int(os.environ.get("OUTCOME_EVAL_BUDGET_SECONDS", "900"))
    )
except ValueError:
    OUTCOME_EVAL_BUDGET_SECONDS = 900

_BATCH_SIZE = 200
_LOOKBACK_DAYS = 60
_RECENT_DAYS = 30
_LIMIT_PCT = 9.5
_EPS = 1e-9


def _as_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _same(a, b) -> bool:
    """价格相等判断（避免浮点直接 == 的误差）。"""
    fa, fb = _as_float(a), _as_float(b)
    return fa is not None and fb is not None and abs(fa - fb) <= _EPS


def _index_map(index_bars: list[dict]) -> dict[str, dict]:
    return {str(bar.get("date") or ""): bar for bar in index_bars}


def _benchmark_return(
    index_by_date: dict[str, dict], entry_date: str, eval_date: str
) -> float | None:
    """基准收益：入场日 ``open`` → 评估日 ``close``；任一日缺失返回 None。"""
    entry_bar = index_by_date.get(entry_date)
    eval_bar = index_by_date.get(eval_date)
    if not entry_bar or not eval_bar:
        return None
    open_ = _as_float(entry_bar.get("open"))
    close = _as_float(eval_bar.get("close"))
    if not open_ or open_ <= 0 or close is None:
        return None
    return (close / open_ - 1) * 100


def _hits(
    is_short: bool, window: list[dict], stop: float | None, target: float | None
) -> tuple[bool | None, bool | None, str | None]:
    """窗口内止损/目标命中与最先命中项（同根双命中记 ``"stop"``）。"""
    hit_stop = None if stop is None else False
    hit_target = None if target is None else False
    first_hit: str | None = None

    for bar in window:
        high = _as_float(bar.get("high"))
        low = _as_float(bar.get("low"))
        if high is None or low is None:
            continue
        stop_hit = stop is not None and (high >= stop if is_short else low <= stop)
        target_hit = target is not None and (
            low <= target if is_short else high >= target
        )
        if stop_hit:
            hit_stop = True
        if target_hit:
            hit_target = True
        if first_hit is None:
            if stop_hit:
                first_hit = "stop"
            elif target_hit:
                first_hit = "target"
    return hit_stop, hit_target, first_hit


def evaluate_signal(
    event: dict, bars: list[dict], index_bars: list[dict]
) -> list[dict]:
    """评估单个信号；返回每个可评估周期的结果行（不可评估的周期不返回）。"""
    if not bars:
        return []

    signal_date = str(event.get("time_key") or "")[:10]
    entry_idx = None
    for idx, bar in enumerate(bars):
        if str(bar.get("date") or "") > signal_date:
            entry_idx = idx
            break
    if entry_idx is None:
        return []

    entry = bars[entry_idx]
    entry_price = _as_float(entry.get("open"))
    if entry_price is None or entry_price <= 0:
        return []

    prev_close = (
        _as_float(bars[entry_idx - 1].get("close")) if entry_idx > 0 else None
    )
    unfillable = (
        _same(entry.get("open"), entry.get("high"))
        and _same(entry.get("open"), entry.get("low"))
        and prev_close is not None
        and prev_close > 0
        and abs(entry_price / prev_close - 1) * 100 >= _LIMIT_PCT - _EPS
    )

    direction = str(event.get("direction") or "neutral").lower()
    is_short = direction == "sell"
    payload = event.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    stop = _as_float(payload.get("stop"))
    target = _as_float(payload.get("target"))
    index_by_date = _index_map(index_bars)

    rows: list[dict] = []
    for horizon in HORIZONS:
        eval_idx = entry_idx + horizon
        if eval_idx >= len(bars):
            continue
        eval_bar = bars[eval_idx]
        eval_close = _as_float(eval_bar.get("close"))

        row = {
            "signal_event_id": event.get("id"),
            "horizon": horizon,
            "entry_date": entry.get("date"),
            "entry_price": entry_price,
            "eval_date": eval_bar.get("date"),
            "return_pct": None,
            "benchmark_code": DEFAULT_BENCHMARK,
            "benchmark_return_pct": None,
            "excess_pct": None,
            "direction_correct": None,
            "max_favorable_pct": None,
            "max_adverse_pct": None,
            "hit_stop": None,
            "hit_target": None,
            "first_hit": None,
            "status": "unfillable" if unfillable else "ok",
        }
        if unfillable:
            rows.append(row)
            continue

        return_pct = (
            (eval_close / entry_price - 1) * 100
            if eval_close is not None
            else None
        )
        benchmark = _benchmark_return(
            index_by_date, str(entry.get("date") or ""), str(eval_bar.get("date") or "")
        )
        excess = (
            return_pct - benchmark
            if return_pct is not None and benchmark is not None
            else None
        )
        if direction == "buy":
            direction_correct = None if return_pct is None else return_pct > 0
        elif direction == "sell":
            direction_correct = None if return_pct is None else return_pct < 0
        else:
            direction_correct = None

        window = bars[entry_idx : eval_idx + 1]
        highs = [
            value
            for bar in window
            if (value := _as_float(bar.get("high"))) is not None
        ]
        lows = [
            value
            for bar in window
            if (value := _as_float(bar.get("low"))) is not None
        ]
        if is_short:
            max_favorable = (
                (min(lows) / entry_price - 1) * 100 if lows else None
            )
            max_adverse = (
                (max(highs) / entry_price - 1) * 100 if highs else None
            )
        else:
            max_favorable = (
                (max(highs) / entry_price - 1) * 100 if highs else None
            )
            max_adverse = (
                (min(lows) / entry_price - 1) * 100 if lows else None
            )

        hit_stop, hit_target, first_hit = _hits(is_short, window, stop, target)

        row.update(
            return_pct=return_pct,
            benchmark_return_pct=benchmark,
            excess_pct=excess,
            direction_correct=direction_correct,
            max_favorable_pct=max_favorable,
            max_adverse_pct=max_adverse,
            hit_stop=hit_stop,
            hit_target=hit_target,
            first_hit=first_hit,
        )
        rows.append(row)

    return rows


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


def _event_start(signal_date: str, lookback: str) -> str:
    """单只股票的读取起点。

    信号日期早于「最近 60 个自然日」时必须从信号日附近读起，否则窗口里
    第一根会被误当成入场根（前视/错价）。多读 10 天用于取入场前收盘价
    （一字板判定需要）。
    """
    if not signal_date:
        return lookback
    earlier = _shift_days(signal_date, -10)
    return min(lookback, earlier) if earlier else lookback


def _read_bars(
    code: str, start: str, end: str, cache: dict[tuple[str, str], list[dict]]
) -> list[dict]:
    """按 ``(code, start)`` 缓存日线：同一代码的 2000 个事件只读一次。"""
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
    """评估一页到期事件（当日线/结果批共用外层缓存与计数）。

    ``cutoff`` 仅用于近期阶段：早于该日期的行留给历史阶段（不记入
    ``attempted``），避免近期批次顺带吃掉历史行后让 keyset 跳过它们。
    """
    batch_events: list[dict] = []
    for event in events:
        event_id = event.get("id")
        if event_id is None or event_id in attempted:
            continue
        if cutoff is not None and str(event.get("time_key") or "")[:10] < cutoff:
            continue
        attempted.add(event_id)
        batch_events.append(event)
    if not batch_events:
        return

    signal_dates = [str(event.get("time_key") or "")[:10] for event in batch_events]
    benchmark_start = min([lookback] + [day for day in signal_dates if day])
    index_bars = _read_bars(
        DEFAULT_BENCHMARK, benchmark_start, end, bars_cache
    )

    batch_rows: list[dict] = []
    for event, signal_date in zip(batch_events, signal_dates):
        event_id = event["id"]
        try:
            bars = _read_bars(
                event.get("code") or "",
                _event_start(signal_date, lookback),
                end,
                bars_cache,
            )
            if not bars:
                result["failed"].append(event_id)
                continue
            rows = evaluate_signal(event, bars, index_bars)
        except Exception as e:  # 单事件失败不拖垮整批
            log.warning(
                "结果评估失败 event=%s: %s: %s",
                event_id,
                type(e).__name__,
                e,
            )
            result["failed"].append(event_id)
            continue

        if not rows:
            result["pending"] += 1
            continue

        batch_rows.extend(rows)
        result["evaluated"] += 1
        if len(batch_rows) >= _BATCH_SIZE:
            signal_store.upsert_outcomes(batch_rows)
            batch_rows = []

    if batch_rows:
        signal_store.upsert_outcomes(batch_rows)


def evaluate_due(today: str) -> dict:
    """评估所有到期 ``active`` 信号（近期 + 历史两阶段）。

    只按 ``time_key DESC`` 取最近 2000 条会让「只缺未来周期」的近期事件占满
    每一批，历史事件永远轮不到。因此分两阶段：

    - **近期**：``time_key[:10] >= today - 30 天``，近期优先，最多一批
      2000 条；
    - **历史**：``left(time_key, 10) < today - 30 天``（字符串比较，空
      ``time_key`` 不报错），按 ``id ASC`` keyset 分页（``after_id``），
      每批 2000 条，直到到期集清空或
      ``OUTCOME_EVAL_BUDGET_SECONDS`` 墙钟预算耗尽。

    已尝试过的事件本轮不重试（``pending``/写失败仍留在到期集合，靠
    ``attempted`` 与 keyset 保证退出）。日线按 ``(code, start)`` 每轮缓存，
    单事件失败只记录、不中断整批；返回两阶段累计计数。
    """
    started = time.monotonic()
    result: dict = {"evaluated": 0, "pending": 0, "failed": []}
    lookback = _lookback_start(today)
    end = str(today or "")[:10]
    cutoff = _shift_days(end, -_RECENT_DAYS) or lookback
    attempted: set[int] = set()
    bars_cache: dict[tuple[str, str], list[dict]] = {}

    # Phase A：近期最多一批（无 before_date → time_key DESC 最新优先）。
    if time.monotonic() - started < OUTCOME_EVAL_BUDGET_SECONDS:
        _evaluate_events(
            signal_store.events_due_for_eval(limit=2000),
            attempted=attempted,
            result=result,
            bars_cache=bars_cache,
            lookback=lookback,
            end=end,
            cutoff=cutoff,
        )
    else:
        log.warning(
            "结果评估达到时间预算 %ss，剩余到期信号留待下次",
            OUTCOME_EVAL_BUDGET_SECONDS,
        )

    # Phase B：历史 keyset 分页（before_date 隐含 id ASC），直到空页/预算。
    last_id = 0
    while True:
        if time.monotonic() - started >= OUTCOME_EVAL_BUDGET_SECONDS:
            log.warning(
                "结果评估达到时间预算 %ss，剩余到期信号留待下次",
                OUTCOME_EVAL_BUDGET_SECONDS,
            )
            break
        page = signal_store.events_due_for_eval(
            before_date=cutoff, after_id=last_id, limit=2000
        )
        if not page:
            break
        last_id = max(int(event["id"]) for event in page)
        _evaluate_events(
            page,
            attempted=attempted,
            result=result,
            bars_cache=bars_cache,
            lookback=lookback,
            end=end,
        )

    return result
