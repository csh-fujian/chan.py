"""组合服务契约：成交校验、持仓重算、估值与汇总。

需要 ``TEST_PG_DSN``；所有 store 调用都指向随机测试 schema（``use_pg``）。
行情一律用 fake manager / fake DuckDB 收盘价，不访问网络。
"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.portfolio import portfolio_store, service

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


class _FakeManager:
    """只回放预置行情的 DataSourceManager 替身。"""

    def __init__(self, quotes: dict[str, dict]):
        self._quotes = quotes
        self.calls: list[list[str]] = []

    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        self.calls.append(list(codes))
        return {code: self._quotes[code] for code in codes if code in self._quotes}


def _buy(account_id: int, code: str, qty: float, price: float, day: str, fee: float = 0.0):
    return service.add_trade(
        account_id,
        {
            "code": code,
            "side": "buy",
            "qty": qty,
            "price": price,
            "fee": fee,
            "traded_at": day,
        },
    )


def _sell(account_id: int, code: str, qty: float, price: float, day: str, fee: float = 0.0):
    return service.add_trade(
        account_id,
        {
            "code": code,
            "side": "sell",
            "qty": qty,
            "price": price,
            "fee": fee,
            "traded_at": day,
        },
    )


def _account(name: str = "服务账户", initial_cash: float = 100000) -> dict:
    return portfolio_store.create_account(name, initial_cash=initial_cash)


def test_sell_exceeding_position_rejected_without_write(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()

    _buy(account["id"], "sh.600000", 100, 10, "2026-01-05")

    with pytest.raises(ValueError, match="卖出数量超过持仓"):
        _sell(account["id"], "sh.600000", 150, 12, "2026-01-06")

    trades = portfolio_store.list_trades(account["id"])
    assert len(trades) == 1
    assert trades[0]["side"] == "buy"

    rows = portfolio_store.list_positions(account["id"])
    assert len(rows) == 1
    assert rows[0]["qty"] == pytest.approx(100)


def test_add_trade_normalizes_code_and_validates_fields(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()

    saved = _buy(account["id"], "600000", 100, 10, "2026-01-05")
    assert saved["code"] == "sh.600000"

    saved = _buy(account["id"], "000001.SZ", 100, 20, "2026-01-06")
    assert saved["code"] == "sz.000001"

    invalid = [
        {"code": "sh.600000", "side": "hold", "qty": 1, "price": 1, "traded_at": "2026-01-05"},
        {"code": "sh.600000", "side": "buy", "qty": 0, "price": 1, "traded_at": "2026-01-05"},
        {"code": "sh.600000", "side": "buy", "qty": 1, "price": 0, "traded_at": "2026-01-05"},
        {"code": "sh.600000", "side": "buy", "qty": 1, "price": 1, "fee": -1, "traded_at": "2026-01-05"},
        {"code": "sh.600000", "side": "buy", "qty": 1, "price": 1, "traded_at": "2026/13/40"},
        {"code": "not-a-code", "side": "buy", "qty": 1, "price": 1, "traded_at": "2026-01-05"},
    ]
    for payload in invalid:
        with pytest.raises(ValueError):
            service.add_trade(account["id"], payload)

    assert len(portfolio_store.list_trades(account["id"])) == 2


def test_rebuild_positions_uses_all_trades_not_default_limit(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "sh.600000", 100, 10, "2026-01-05")

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("重算不应使用默认 500 截断的 list_trades")

    monkeypatch.setattr(portfolio_store, "list_trades", _forbidden)

    rows = service.rebuild_positions(account["id"])
    assert [row["code"] for row in rows] == ["sh.600000"]
    assert rows[0]["qty"] == pytest.approx(100)


def test_valuations_with_quotes(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "sh.600000", 100, 10, "2026-01-05")

    manager = _FakeManager(
        {"sh.600000": {"name": "浦发银行", "price": 11, "change_pct": 1.5}}
    )
    monkeypatch.setattr(service, "get_manager", lambda: manager)

    data = service.valuations(account["id"])

    assert manager.calls == [["sh.600000"]]
    row = data["positions"][0]
    assert row["code"] == "sh.600000"
    assert row["name"] == "浦发银行"
    assert row["qty"] == pytest.approx(100)
    assert row["avg_cost"] == pytest.approx(10)
    assert row["price"] == pytest.approx(11)
    assert row["cost_value"] == pytest.approx(1000)
    assert row["market_value"] == pytest.approx(1100)
    assert row["unrealized_pnl"] == pytest.approx(100)
    assert row["pnl_pct"] == pytest.approx(10)
    assert row["day_change_pct"] == pytest.approx(1.5)
    assert row["weight"] == pytest.approx(round(1100 / 101100 * 100, 2))
    assert row["price_source"] == "quote"

    summary = data["summary"]
    assert summary["cash"] == pytest.approx(100000)
    assert summary["market_value"] == pytest.approx(1100)
    assert summary["total_assets"] == pytest.approx(101100)
    assert summary["unrealized_pnl"] == pytest.approx(100)
    assert summary["realized_pnl_total"] == pytest.approx(0)
    assert summary["total_pnl"] == pytest.approx(100)
    assert summary["position_count"] == 1


def test_valuations_falls_back_to_latest_close_and_skips_unknown_price(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "sh.600000", 100, 10, "2026-01-05")
    _buy(account["id"], "sz.000001", 100, 20, "2026-01-05")
    _buy(account["id"], "sz.000002", 10, 5, "2026-01-05")

    manager = _FakeManager(
        {"sh.600000": {"name": "浦发银行", "price": 11, "change_pct": 1.5}}
    )
    monkeypatch.setattr(service, "get_manager", lambda: manager)
    monkeypatch.setattr(
        service.stock_store,
        "_get_latest_close_from_duckdb",
        lambda codes: {"sz.000001": {"close": 20}} if "sz.000001" in codes else {},
    )

    data = service.valuations(account["id"])
    rows = {row["code"]: row for row in data["positions"]}

    assert rows["sh.600000"]["price_source"] == "quote"
    assert rows["sz.000001"]["price"] == pytest.approx(20)
    assert rows["sz.000001"]["price_source"] == "close"
    assert rows["sz.000001"]["day_change_pct"] is None
    assert rows["sz.000001"]["market_value"] == pytest.approx(2000)

    unknown = rows["sz.000002"]
    assert unknown["price"] is None
    assert unknown["market_value"] is None
    assert unknown["unrealized_pnl"] is None
    assert unknown["pnl_pct"] is None
    assert unknown["weight"] == pytest.approx(0)
    assert unknown["price_source"] is None

    summary = data["summary"]
    assert summary["market_value"] == pytest.approx(3100)
    assert summary["total_assets"] == pytest.approx(103100)
    assert summary["unrealized_pnl"] == pytest.approx(100)
    assert summary["position_count"] == 3


def test_summary_keeps_lifetime_realized_after_full_close_and_reopen(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "sh.600000", 100, 10, "2026-01-05")
    _sell(account["id"], "sh.600000", 100, 12, "2026-01-06")

    manager = _FakeManager({"sh.600000": {"name": "浦发银行", "price": 10}})
    monkeypatch.setattr(service, "get_manager", lambda: manager)

    closed = service.valuations(account["id"])
    assert closed["positions"] == []
    assert closed["summary"]["position_count"] == 0
    # 清仓后持仓表为空，但生命周期已实现盈亏不能丢。
    assert closed["summary"]["realized_pnl_total"] == pytest.approx(200)
    assert closed["summary"]["unrealized_pnl"] == pytest.approx(0)
    assert closed["summary"]["total_pnl"] == pytest.approx(200)

    _buy(account["id"], "sh.600000", 100, 11, "2026-01-07")

    reopened = service.valuations(account["id"])
    row = reopened["positions"][0]
    assert row["qty"] == pytest.approx(100)
    assert row["avg_cost"] == pytest.approx(11)
    assert row["unrealized_pnl"] == pytest.approx(-100)
    assert row["pnl_pct"] == pytest.approx(round(-100 / 1100 * 100, 2))

    summary = reopened["summary"]
    assert summary["cash"] == pytest.approx(100000)
    assert summary["market_value"] == pytest.approx(1000)
    assert summary["total_assets"] == pytest.approx(101000)
    assert summary["realized_pnl_total"] == pytest.approx(200)
    assert summary["unrealized_pnl"] == pytest.approx(-100)
    assert summary["total_pnl"] == pytest.approx(100)


def test_delete_trade_rebuilds_positions(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "sh.600000", 100, 10, "2026-01-05")
    second = _buy(account["id"], "sh.600000", 100, 20, "2026-01-06")

    assert service.delete_trade(second["id"]) is True
    assert service.delete_trade(second["id"]) is False

    rows = portfolio_store.list_positions(account["id"])
    assert len(rows) == 1
    assert rows[0]["qty"] == pytest.approx(100)
    assert rows[0]["avg_cost"] == pytest.approx(10)
