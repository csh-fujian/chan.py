"""持仓推导契约（纯函数，不依赖 PG）。

手工序列（移动加权平均法，费用计入成本）：
- 买 100@10 费 5 → avg=(0+10*100+5)/100=10.05
- 买 100@12 费 5 → avg=(10.05*100+12*100+5)/200=11.05
- 卖 150@13 费 5 → realized=(13-11.05)*150-5=287.5，剩 50@11.05
"""

from __future__ import annotations

import pytest

from WebAPI.portfolio import positions

TOL = 1e-9


def _trade(
    trade_id: int,
    code: str,
    side: str,
    qty: float,
    price: float,
    fee: float = 0.0,
    traded_at: str = "2026-01-05",
) -> dict:
    return {
        "id": trade_id,
        "code": code,
        "side": side,
        "qty": qty,
        "price": price,
        "fee": fee,
        "traded_at": traded_at,
    }


def test_weighted_average_includes_fee_and_sell_realizes_profit():
    trades = [
        _trade(1, "sh.600000", "buy", 100, 10, 5, "2026-01-05"),
        _trade(2, "sh.600000", "buy", 100, 12, 5, "2026-01-06"),
        _trade(3, "sh.600000", "sell", 150, 13, 5, "2026-01-07"),
    ]

    rows = positions.rebuild(7, trades)

    assert len(rows) == 1
    row = rows[0]
    assert row["code"] == "sh.600000"
    assert abs(row["qty"] - 50) <= TOL
    assert abs(row["avg_cost"] - 11.05) <= TOL
    assert abs(row["realized_pnl"] - 287.5) <= TOL


def test_rebuild_sorts_by_traded_at_then_id():
    # 逆序传入；同一交易日按 id 升序，卖出必须排在买入之后。
    trades = [
        _trade(9, "sz.000001", "sell", 100, 12, 0, "2026-01-06"),
        _trade(1, "sz.000001", "buy", 100, 10, 0, "2026-01-05"),
        _trade(2, "sz.000001", "buy", 50, 11, 0, "2026-01-06"),
    ]

    rows = positions.rebuild(1, trades)

    assert len(rows) == 1
    assert abs(rows[0]["qty"] - 50) <= TOL
    # (100*10 + 50*11) / 150 = 10.33333… → 4 位小数
    assert abs(rows[0]["avg_cost"] - 10.3333) <= TOL


def test_sell_exceeding_position_raises():
    trades = [
        _trade(1, "sh.600000", "buy", 100, 10),
        _trade(2, "sh.600000", "sell", 150, 11, traded_at="2026-01-06"),
    ]

    with pytest.raises(ValueError, match="卖出数量超过持仓"):
        positions.rebuild(1, trades)


def test_zero_quantity_code_is_removed():
    trades = [
        _trade(1, "sh.600000", "buy", 100, 10),
        _trade(2, "sh.600000", "sell", 100, 11, traded_at="2026-01-06"),
    ]

    assert positions.rebuild(1, trades) == []


def test_multiple_codes_and_realized_accumulates():
    trades = [
        _trade(1, "sh.600000", "buy", 100, 10, 0, "2026-01-05"),
        _trade(2, "sz.000001", "buy", 200, 20, 0, "2026-01-05"),
        _trade(3, "sh.600000", "sell", 20, 12, 2, "2026-01-06"),
        _trade(4, "sh.600000", "sell", 30, 9, 1, "2026-01-07"),
    ]

    rows = positions.rebuild(1, trades)
    by_code = {row["code"]: row for row in rows}

    assert set(by_code) == {"sh.600000", "sz.000001"}
    assert abs(by_code["sh.600000"]["qty"] - 50) <= TOL
    assert abs(by_code["sh.600000"]["avg_cost"] - 10) <= TOL
    # (12-10)*20-2 = 38；(9-10)*30-1 = -31；合计 7。
    assert abs(by_code["sh.600000"]["realized_pnl"] - 7) <= TOL
    assert abs(by_code["sz.000001"]["qty"] - 200) <= TOL
    assert abs(by_code["sz.000001"]["avg_cost"] - 20) <= TOL


def test_empty_trades_return_empty_list():
    assert positions.rebuild(1, []) == []
