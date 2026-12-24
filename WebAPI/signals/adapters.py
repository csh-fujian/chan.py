"""各来源产出 → 统一 ``SignalRow`` 的只读适配器（design D2）。

四类来源：
- ``bsp``      ← ``bsp_store.query_bsp``（分页取全）+ ``chan_structure`` 推导止损/目标
- ``pattern``  ← ``pattern_store.query_patterns``（分页取全）
- ``strategy`` ← ``strategy_signal`` 直接 SQL
- ``monitor``  ← ``monitor`` 直接 SQL（入场 + 已结算）

本模块只读，不改任何来源表的写入逻辑与结构。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from .. import bsp_store, pattern_store
from . import signal_store
from .signal_store import SignalRow

log = logging.getLogger("signals.adapters")

PAGE_SIZE = 500
MARKET = "cn"

BSP_SOURCE = "bsp_index"
PATTERN_SOURCE = "pattern_signal"
STRATEGY_SOURCE = "strategy_signal:is_buy"
MONITOR_SOURCE = "monitor"


# ---------------------------------------------------------------- 去重键

def bsp_dedup_key(code: str, kl_type: str, bsp_type: str, time_key: str) -> str:
    return f"bsp:{code}:{kl_type}:{bsp_type}:{time_key}"


def pattern_dedup_key(
    code: str, kl_type: str, pattern_type: str, confirm_time_key: str
) -> str:
    return f"pattern:{code}:{kl_type}:{pattern_type}:{confirm_time_key}"


# ---------------------------------------------------------------- BSP 止损/目标

def _instant_ms(bsp_date: str) -> int | None:
    """买卖点时刻：``bsp_date`` 当日 15:00（本地时区）→ 毫秒。"""
    text = str(bsp_date or "")[:10]
    try:
        dt = datetime.strptime(f"{text} 15:00", "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def _num(value) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _bi_bounds(bi: dict) -> tuple[int | None, int | None]:
    begin = bi.get("begin") or {}
    end = bi.get("end") or {}
    return _num(begin.get("t")), _num(end.get("t"))


def _pick_bi(bis: list[dict], instant: int) -> dict | None:
    """优先取区间包含该时刻的笔，否则取 end.t 最接近且早于该时刻的笔。"""
    containing: list[tuple[float, dict]] = []
    earlier: list[tuple[float, dict]] = []
    for bi in bis:
        begin_t, end_t = _bi_bounds(bi)
        if begin_t is None or end_t is None:
            continue
        if begin_t <= instant <= end_t:
            containing.append((end_t, bi))
        elif end_t <= instant:
            earlier.append((end_t, bi))
    if containing:
        return max(containing, key=lambda pair: pair[0])[1]
    if earlier:
        return max(earlier, key=lambda pair: pair[0])[1]
    return None


def _pick_zs(zss: list[dict], instant: int) -> dict | None:
    """``begin_t`` 不晚于该时刻的最后一个中枢。"""
    candidates: list[tuple[float, dict]] = []
    for zs in zss:
        begin_t = _num(zs.get("begin_t"))
        if begin_t is None or begin_t > instant:
            continue
        candidates.append((begin_t, zs))
    if not candidates:
        return None
    return max(candidates, key=lambda pair: pair[0])[1]


def bsp_stop_target(
    code: str,
    kl_type: str,
    bsp_date: str,
    is_buy: bool,
    _structure: dict | None = None,
) -> tuple[float | None, float | None]:
    """按结构推导买卖点止损/目标（不改 ``bsp_index`` 表结构）。

    买点：``stop = min(begin.v, end.v)``、``target = 中枢 high``；
    卖点：``stop = max(begin.v, end.v)``、``target = 中枢 low``。
    结构缺失返回 ``(None, None)``（各字段独立，能取到一侧就给一侧）。
    """
    structure = _structure
    if structure is None:
        structure = bsp_store.get_chan_structure(code, kl_type)
    if not structure:
        return (None, None)

    instant = _instant_ms(bsp_date)
    if instant is None:
        return (None, None)

    stop = None
    bi = _pick_bi(list(structure.get("bi") or []), instant)
    if bi is not None:
        begin_v = _num((bi.get("begin") or {}).get("v"))
        end_v = _num((bi.get("end") or {}).get("v"))
        if begin_v is not None and end_v is not None:
            stop = min(begin_v, end_v) if is_buy else max(begin_v, end_v)

    target = None
    zs = _pick_zs(list(structure.get("zs") or []), instant)
    if zs is not None:
        target = _num(zs.get("high") if is_buy else zs.get("low"))

    return (stop, target)


# ---------------------------------------------------------------- BSP 行

def _bsp_row(item: dict, structure_cache: dict) -> SignalRow:
    code = str(item.get("code") or "")
    kl_type = str(item.get("kl_type") or "")
    autype = str(item.get("autype") or "QFQ")
    bsp_type = str(item.get("bsp_type") or "")
    time_key = str(item.get("time_key") or "")
    bsp_date = str(item.get("bsp_date") or "")
    is_buy = bool(item.get("is_buy"))

    # 结构缓存按 (code, kl_type, autype) 隔离：同一代码的复权口径不同，
    # 结构价位也不同；漏 autype 会让先读到的口径污染另一口径的止损/目标。
    cache_key = (code, kl_type, autype)
    if cache_key not in structure_cache:
        structure = bsp_store.get_chan_structure(code, kl_type, autype)
        # 统一成结构字典，避免缺失结构时每条买卖点都重新读一次
        structure_cache[cache_key] = structure or {"bi": [], "zs": []}
    stop, target = bsp_stop_target(
        code, kl_type, bsp_date, is_buy,
        _structure=structure_cache[cache_key],
    )
    # 同侧校验（R15/D5）：已确认结构可能晚于信号或回退到更早的笔，推导出的
    # 价位若落在信号价的错误一侧就置空——宁可没有止损/目标，也不给反向导引。
    price = _num(item.get("price"))
    if price is not None:
        if is_buy:
            if stop is not None and not stop < price:
                stop = None
            if target is not None and not price < target:
                target = None
        else:
            if stop is not None and not stop > price:
                stop = None
            if target is not None and not price > target:
                target = None

    grade = item.get("grade_score")
    payload: dict[str, Any] = {
        "source_ref": BSP_SOURCE,
        "bsp_date": bsp_date,
        "price": item.get("price"),
        "is_sure": item.get("is_sure"),
        "ladder": item.get("ladder"),
        "entry_point": item.get("entry_point"),
        "stop": stop,
        "target": target,
    }
    if item.get("entry_method") is not None:
        payload["entry_method"] = item.get("entry_method")
    if item.get("entry_level") is not None:
        payload["entry_level"] = item.get("entry_level")
    return {
        "kind": "bsp",
        "market": MARKET,
        "code": code,
        "kl_type": kl_type,
        "type": bsp_type,
        "direction": "buy" if is_buy else "sell",
        "time_key": time_key,
        "dedup_key": bsp_dedup_key(code, kl_type, bsp_type, time_key),
        "grade_score": float(grade) if grade is not None else None,
        "payload": payload,
        "source_ref": BSP_SOURCE,
    }


def bsp_rows() -> list[SignalRow]:
    """全部买卖点（分页取全）。"""
    rows: list[SignalRow] = []
    structure_cache: dict = {}
    page = 1
    while True:
        data = bsp_store.query_bsp(page=page, page_size=PAGE_SIZE)
        items = data.get("items") or []
        for item in items:
            rows.append(_bsp_row(item, structure_cache))
        total = data.get("total") or 0
        if not items or page * PAGE_SIZE >= total:
            break
        page += 1
    return rows


# ---------------------------------------------------------------- 形态行

def _pattern_row(item: dict) -> SignalRow:
    code = str(item.get("code") or "")
    kl_type = str(item.get("kl_type") or "")
    pattern_type = str(item.get("pattern_type") or "")
    confirm_time_key = str(item.get("confirm_time_key") or "")
    direction = str(item.get("direction") or "buy")

    detail = item.get("detail")
    detail = detail if isinstance(detail, dict) else {}
    predict = detail.get("predict")
    predict = predict if isinstance(predict, dict) else None
    price = _num(item.get("price"))
    ref_price = _num(predict.get("pre_ref_price")) if predict else None

    # 预测参考价是「突破线」：未确认时它是目标位；确认后价格已越过该线，
    # 再当目标会导致 hit_target 从确认当天起恒为真。确认后它只能作失效线
    # （止损）；落在错误一侧则两者都不给（D5 允许为空）。
    stop = None
    target = None
    if predict is not None and ref_price is not None and price is not None:
        outcome = predict.get("outcome")
        if outcome is None:
            # 更早的预测行没有 outcome：detail.confirmed=False 即 pending
            outcome = "pending" if detail.get("confirmed") is False else "confirmed"
        if outcome == "pending" and (
            (direction == "buy" and ref_price > price)
            or (direction != "buy" and ref_price < price)
        ):
            target = ref_price
        elif outcome == "confirmed" and (
            (direction == "buy" and ref_price < price)
            or (direction != "buy" and ref_price > price)
        ):
            stop = ref_price

    score = item.get("score")
    return {
        "kind": "pattern",
        "market": MARKET,
        "code": code,
        "kl_type": kl_type,
        "type": pattern_type,
        "direction": direction,
        "time_key": confirm_time_key,
        "dedup_key": pattern_dedup_key(
            code, kl_type, pattern_type, confirm_time_key
        ),
        "grade_score": float(score) if score is not None else None,
        "payload": {
            "source_ref": PATTERN_SOURCE,
            "price": item.get("price"),
            "score": score,
            "qual": item.get("qual"),
            "predict": predict,
            "stop": stop,
            "target": target,
        },
        "source_ref": PATTERN_SOURCE,
    }


def pattern_rows() -> list[SignalRow]:
    """全部形态信号（分页取全；``query_patterns`` 信封无 page/page_size）。

    ``invalid=True`` 的来源行视为已失效：跳过不产出，交由
    ``invalidate_missing`` 把台账里同键的 active 行标成 invalidated。
    """
    rows: list[SignalRow] = []
    page = 1
    while True:
        data = pattern_store.query_patterns(page=page, page_size=PAGE_SIZE)
        items = data.get("items") or []
        for item in items:
            if item.get("invalid"):
                continue
            rows.append(_pattern_row(item))
        total = data.get("total") or 0
        if not items or page * PAGE_SIZE >= total:
            break
        page += 1
    return rows


# ---------------------------------------------------------------- 策略行

def _date_str(value) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return str(value.isoformat())[:10]
    return str(value)[:10]


def _strategy_row(row: dict) -> SignalRow:
    task_id = row.get("task_id")
    code = str(row.get("code") or "")
    signal_date = _date_str(row.get("signal_date"))
    state = str(row.get("state") or "")
    is_buy = bool(row.get("is_buy"))
    return {
        "kind": "strategy",
        "market": MARKET,
        "code": code,
        "kl_type": "",
        "type": state,
        "direction": "buy" if is_buy else "sell",
        "time_key": signal_date,
        # strategy_signal 唯一键为 (task_id, code, signal_date)：task 必须入键，
        # 否则不同任务的同股同日信号会互相吞掉；state 变化只更新 payload。
        "dedup_key": f"strategy:{task_id}:{code}:{signal_date}",
        "grade_score": None,
        "payload": {
            "source_ref": STRATEGY_SOURCE,
            "task_id": task_id,
            "state": state,
            "entry_ref_price": row.get("entry_ref_price"),
            # stop 供结果评估判定 hit_stop；stop_ref_price 保留展示原值。
            "stop": row.get("stop_ref_price"),
            "stop_ref_price": row.get("stop_ref_price"),
        },
        "source_ref": STRATEGY_SOURCE,
    }


def strategy_rows() -> list[SignalRow]:
    rows = _query_all(
        "SELECT task_id, code, signal_date, state, is_buy, "
        "entry_ref_price, stop_ref_price "
        "FROM strategy_signal ORDER BY signal_date, code"
    )
    return [_strategy_row(row) for row in rows]


# ---------------------------------------------------------------- 监控行

def _monitor_rows(rows: list[dict]) -> list[SignalRow]:
    out: list[SignalRow] = []
    for row in rows:
        monitor_id = row.get("id")
        code = str(row.get("code") or "")
        kl_type = str(row.get("kl_type") or "")
        # 缺 monitor_start_time 的监控没有有效入场时点：跳过，避免生成一条
        # time_key 为空、永远 active 的垃圾信号（也会破坏日期过滤）。
        raw_start = row.get("monitor_start_time")
        if isinstance(raw_start, datetime):
            dt = raw_start.astimezone() if raw_start.tzinfo is not None else raw_start
            start_time = dt.strftime("%Y-%m-%d %H:%M:%S")
        else:
            start_time = str(raw_start or "").strip()
        if not start_time:
            continue
        out.append(
            {
                "kind": "monitor",
                "market": MARKET,
                "code": code,
                "kl_type": kl_type,
                "type": "entry",
                "direction": "neutral",
                "time_key": start_time,
                "dedup_key": f"monitor:{monitor_id}:entry",
                "grade_score": None,
                "payload": {
                    "source_ref": MONITOR_SOURCE,
                    "price": row.get("entry_price"),
                },
                "source_ref": MONITOR_SOURCE,
            }
        )
        if row.get("status") == "completed" and row.get("sold_at") is not None:
            payload = {
                "source_ref": MONITOR_SOURCE,
                "price": row.get("sold_price"),
            }
            if row.get("pnl_pct") is not None:
                payload["pnl_pct"] = row.get("pnl_pct")
            out.append(
                {
                    "kind": "monitor",
                    "market": MARKET,
                    "code": code,
                    "kl_type": kl_type,
                    "type": "settle",
                    "direction": "neutral",
                    "time_key": _date_str(row.get("sold_at")),
                    "dedup_key": f"monitor:{monitor_id}:settle",
                    "grade_score": None,
                    "payload": payload,
                    "source_ref": MONITOR_SOURCE,
                }
            )
    return out


def monitor_rows() -> list[SignalRow]:
    rows = _query_all(
        "SELECT id, code, kl_type, monitor_start_time, entry_price, status, "
        "sold_price, sold_at, pnl_pct FROM monitor ORDER BY id"
    )
    return _monitor_rows(rows)


# ---------------------------------------------------------------- 辅助

def _query_all(sql: str) -> list[dict]:
    """直接 SQL 读来源表（列名转 dict）。PG 不可达返回空。"""
    conn = signal_store._get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            names = [desc[0] for desc in cur.description]
            return [dict(zip(names, row)) for row in cur.fetchall()]
    finally:
        conn.close()
