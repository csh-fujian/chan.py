"""持仓推导：由成交流水计算移动加权平均成本与已实现盈亏。

纯函数，不访问数据库；账户 id 仅用于调用方语义，不参与计算。

规则（与 Phase 3 计划一致）：
- 成交流按 ``(traded_at, id)`` 升序处理，同日多笔按录入顺序；
- 买入把费用计入成本：``avg = (avg * qty + price * q + fee) / (qty + q)``；
- 卖出实现盈亏并按数量冲减持仓：``realized += (price - avg) * q - fee``；
- 卖出数量超过当前持仓抛 ``ValueError("卖出数量超过持仓")``；
- 结果按代码排序；数量归零（``qty <= 1e-9``）的代码从结果中移除。

精度：数量/价格保留 4 位小数，金额保留 2 位；比较用 ``1e-9`` 容差。
"""

from __future__ import annotations

from datetime import date
from typing import Any

_QTY_EPS = 1e-9


def _date_key(traded_at: Any) -> str:
    """成交流排序用的日期键（统一为 ``YYYY-MM-DD``）。"""
    if isinstance(traded_at, date):  # datetime 也是 date 的子类
        return traded_at.strftime("%Y-%m-%d")
    raw = str(traded_at or "")
    return raw[:10]


def _trade_id(trade: dict) -> int:
    try:
        return int(trade.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _sort_key(trade: dict) -> tuple[str, int]:
    return (_date_key(trade.get("traded_at")), _trade_id(trade))


def _qty(value: Any) -> float:
    try:
        return round(float(value or 0), 4)
    except (TypeError, ValueError):
        return 0.0


def _money(value: Any) -> float:
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def rebuild(account_id: int, trades: list[dict]) -> list[dict]:
    """按成交流推导当前持仓。

    返回 ``[{code, qty, avg_cost, realized_pnl}, ...]``（按代码升序）；
    已清仓的代码不返回。
    """
    state: dict[str, dict[str, float]] = {}

    for trade in sorted(trades or [], key=_sort_key):
        code = str(trade.get("code") or "").strip()
        if not code:
            continue
        side = str(trade.get("side") or "").strip().lower()
        qty = _qty(trade.get("qty"))
        price = round(float(trade.get("price") or 0), 4)
        fee = _money(trade.get("fee"))

        position = state.setdefault(
            code, {"qty": 0.0, "avg_cost": 0.0, "realized_pnl": 0.0}
        )

        if side == "buy":
            total_qty = round(position["qty"] + qty, 4)
            if total_qty <= _QTY_EPS:
                # 数量非正不构成有效持仓（输入校验由上层负责）。
                continue
            total_cost = position["avg_cost"] * position["qty"] + price * qty + fee
            position["qty"] = total_qty
            position["avg_cost"] = round(total_cost / total_qty, 4)
        elif side == "sell":
            if qty - position["qty"] > _QTY_EPS:
                raise ValueError("卖出数量超过持仓")
            position["realized_pnl"] = round(
                position["realized_pnl"]
                + (price - position["avg_cost"]) * qty
                - fee,
                2,
            )
            position["qty"] = round(position["qty"] - qty, 4)
        else:
            raise ValueError(f"未知成交方向: {side}")

        if position["qty"] <= _QTY_EPS:
            del state[code]

    return [
        {
            "code": code,
            "qty": round(position["qty"], 4),
            "avg_cost": round(position["avg_cost"], 4),
            "realized_pnl": round(position["realized_pnl"], 2),
        }
        for code, position in sorted(state.items())
        if position["qty"] > _QTY_EPS
    ]
