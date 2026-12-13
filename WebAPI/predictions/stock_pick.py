# -*- coding: utf-8 -*-
"""选股结果落 ``prediction_event``（Phase 5 Task 5.4）。

``multi_axis`` 策略返回的候选是**选股结果**，本模块把它们写成
``prediction_event(kind='stock_pick')``，供 Phase 3.2 的 T+N 评估闭环。

**止损/目标必须齐备才落账**：``WebAPI/predictions/outcome.py::to_outcome_event``
虽然允许 payload 缺 ``stop/target``（只算收益、不算命中），但选股候选没有
这两个价位就无法做止损/目标复盘，只会给台账添噪音。因此：

- ``stop`` / ``target`` 任一缺失/非正数 → **跳过该条**（只留在选股结果里）；
- payload 放在 ``evidence_json["payload"]``（表结构没有独立 payload 列，
  ``to_outcome_event`` 会回退读取这一层）；
- ``direction`` 固定 ``buy``（策略只选买点）。

落库失败（PG 不可用）返回 0，不抛异常（与其它 store 的失败开放一致）。
"""

from __future__ import annotations

import logging

from . import prediction_store

log = logging.getLogger("predictions.stock_pick")

KIND = "stock_pick"
DEFAULT_VERDICT = "候选"


def _price(value) -> float | None:
    """止损/目标价：非数字、NaN、非正数一律视为缺失。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    if number <= 0:
        return None
    return number


def _score(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return int(round(number))


def persist_stock_picks(
    items: list[dict], trade_date: str, *, market: str = "cn"
) -> int:
    """把选股候选写入 ``prediction_event(kind='stock_pick')``。

    返回**实际提交的行数**（止损/目标齐备的候选数）；PG 不可用返回 0。
    """
    date = str(trade_date or "")[:10]
    if not date:
        return 0

    rows: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "")
        stop = _price(item.get("stop"))
        target = _price(item.get("target"))
        if not code or stop is None or target is None:
            continue

        payload = {
            "code": code,
            "direction": "buy",
            "time_key": str(item.get("time_key") or date),
            "stop": stop,
            "target": target,
        }
        axes = item.get("axes")
        rows.append(
            {
                "kind": KIND,
                "market": market,
                "target_type": "stock",
                "target_key": code,
                "trade_date": date,
                "verdict": DEFAULT_VERDICT,
                "score": _score(item.get("score")),
                "qual": None,
                "axes_json": axes if isinstance(axes, dict) else {},
                "evidence_json": {
                    "payload": payload,
                    "reasons": list(item.get("reasons") or [])[:3],
                    "price": _price(item.get("price")),
                },
                "dedup_key": f"{KIND}:stock:{code}:{date}",
            }
        )

    if not rows:
        return 0

    # 用 upsert_many 而不是 upsert_kind：stock_pick 首次批量写入不应被标成
    # ``backfilled``（否则将来接通知时首日候选会被当历史回填过滤）。
    result = prediction_store.upsert_many(rows)
    if not result.get("persisted"):
        log.warning("选股候选落库失败（PG 不可用或写入异常）: %d 条", len(rows))
        return 0
    return len(rows)


__all__ = ["KIND", "persist_stock_picks"]
