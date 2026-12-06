"""市场广度计算：涨跌家数、涨跌停、中位涨幅与成交额。

输入为「全市场快照」行（``change_pct`` / ``amount``，值可为 ``None``）：

- 涨/跌/平只统计 ``change_pct`` 非 ``None`` 的行（停牌、无涨跌幅的行跳过）；
- 涨停 ``change_pct >= 9.8``，跌停 ``<= -9.8``（含边界）；
- ``median_change_pct`` 取有效涨跌幅的中位数，``total_amount`` 为有效成交额之和；
- ``total`` = 涨 + 跌 + 平；空输入（或无有效涨跌幅）时计数为 0、比率/中位数为
  ``None``、成交额为 ``0.0``。

比率与百分比统一保留 4 位小数，成交额保留 2 位。
"""

from __future__ import annotations

import math
from statistics import median

LIMIT_UP_PCT = 9.8
LIMIT_DOWN_PCT = -9.8


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def compute(spot_rows: list[dict]) -> dict:
    """由全市场快照行计算广度指标（见模块文档）。"""
    changes: list[float] = []
    up = down = flat = limit_up = limit_down = 0
    total_amount = 0.0

    for row in spot_rows or []:
        if not isinstance(row, dict):
            continue

        change_pct = _to_float(row.get("change_pct"))
        if change_pct is not None:
            changes.append(change_pct)
            if change_pct > 0:
                up += 1
            elif change_pct < 0:
                down += 1
            else:
                flat += 1
            if change_pct >= LIMIT_UP_PCT:
                limit_up += 1
            if change_pct <= LIMIT_DOWN_PCT:
                limit_down += 1

        amount = _to_float(row.get("amount"))
        if amount is not None:
            total_amount += amount

    total = up + down + flat
    return {
        "up": up,
        "down": down,
        "flat": flat,
        "limit_up": limit_up,
        "limit_down": limit_down,
        "total": total,
        "up_ratio": round(up / total, 4) if total else None,
        "median_change_pct": (
            round(float(median(changes)), 4) if changes else None
        ),
        "total_amount": round(total_amount, 2),
    }


__all__ = ["LIMIT_DOWN_PCT", "LIMIT_UP_PCT", "compute"]
