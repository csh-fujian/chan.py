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
    # weight 是持仓权重：唯一已定价持仓 → 100%；asset_weight 才含现金。
    assert row["weight"] == pytest.approx(100.0)
    assert row["asset_weight"] == pytest.approx(round(1100 / 101100 * 100, 2))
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
        lambda codes: (
            {"sz.000001": {"close": 20, "change_pct": -1.25}}
            if "sz.000001" in codes
            else {}
        ),
    )
    monkeypatch.setattr(
        service.stock_store,
        "get_stock_name",
        lambda code: {"sz.000001": "平安银行"}.get(code),
    )

    data = service.valuations(account["id"])
    rows = {row["code"]: row for row in data["positions"]}

    assert rows["sh.600000"]["price_source"] == "quote"
    assert rows["sz.000001"]["price"] == pytest.approx(20)
    assert rows["sz.000001"]["price_source"] == "close"
    # 回退收盘价带回涨跌幅与名称。
    assert rows["sz.000001"]["day_change_pct"] == pytest.approx(-1.25)
    assert rows["sz.000001"]["name"] == "平安银行"
    assert rows["sz.000001"]["market_value"] == pytest.approx(2000)

    unknown = rows["sz.000002"]
    assert unknown["price"] is None
    assert unknown["market_value"] is None
    assert unknown["unrealized_pnl"] is None
    assert unknown["pnl_pct"] is None
    assert unknown["weight"] is None
    assert unknown["asset_weight"] is None
    assert unknown["name"] == "sz.000002"
    assert unknown["price_source"] is None

    # 持仓权重只按已定价持仓分摊：1100 + 2000 → 合计 100%。
    assert rows["sh.600000"]["weight"] == pytest.approx(round(1100 / 3100 * 100, 2))
    assert rows["sz.000001"]["weight"] == pytest.approx(round(2000 / 3100 * 100, 2))
    assert sum(
        row["weight"] for row in data["positions"] if row["weight"] is not None
    ) == pytest.approx(100, abs=0.05)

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


def test_strict_ledger_read_failure_blocks_trade_and_keeps_positions(
    pg_conn, monkeypatch
):
    """账本严格读取失败必须 503 语义，且不插入成交、不改动持仓。"""
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "sh.600000", 100, 10, "2026-01-05")

    before_trades = portfolio_store.list_trades(account["id"])
    before_positions = portfolio_store.list_positions(account["id"])

    def _unavailable(_account_id):
        raise portfolio_store.StoreUnavailable("读取组合成交失败")

    monkeypatch.setattr(
        portfolio_store, "list_all_trades_strict", _unavailable
    )

    with pytest.raises(portfolio_store.StoreUnavailable):
        _buy(account["id"], "sh.600000", 100, 11, "2026-01-06")

    assert portfolio_store.list_trades(account["id"]) == before_trades
    assert portfolio_store.list_positions(account["id"]) == before_positions


def test_add_trade_compensates_when_replace_positions_fails(pg_conn, monkeypatch):
    """成交已插入、持仓覆盖失败时，补偿删除该成交，账本/持仓保持一致。"""
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()

    order: list[tuple[str, int]] = []
    real_delete = portfolio_store.delete_trade

    def _delete_spy(trade_id):
        order.append(("delete", int(trade_id)))
        return real_delete(trade_id)

    def _replace_boom(account_id, _rows):
        # 失败时成交已写入（账本应为 1 条），记录调用顺序与状态。
        order.append(("replace", len(portfolio_store.list_trades(account_id))))
        raise RuntimeError("replace failed")

    monkeypatch.setattr(portfolio_store, "delete_trade", _delete_spy)
    monkeypatch.setattr(portfolio_store, "replace_positions", _replace_boom)

    with pytest.raises(RuntimeError, match="replace failed"):
        _buy(account["id"], "sh.600000", 100, 10, "2026-01-05")

    assert order[0] == ("replace", 1)  # 先插入成交，再尝试覆盖持仓
    assert order[1][0] == "delete"  # 覆盖失败后补偿删除
    assert portfolio_store.list_trades(account["id"]) == []
    assert portfolio_store.list_positions(account["id"]) == []


def test_weights_sum_to_100_with_one_unpriced(pg_conn, monkeypatch):
    """持仓权重按已定价持仓分摊；无价格持仓 weight=None 且不进分母。"""
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "sh.600000", 100, 10, "2026-01-05")
    _buy(account["id"], "sz.000001", 100, 20, "2026-01-05")
    _buy(account["id"], "sz.000002", 10, 5, "2026-01-05")

    manager = _FakeManager(
        {
            "sh.600000": {"name": "浦发银行", "price": 12},
            "sz.000001": {"name": "平安银行", "price": 25},
        }
    )
    monkeypatch.setattr(service, "get_manager", lambda: manager)
    monkeypatch.setattr(
        service.stock_store, "_get_latest_close_from_duckdb", lambda codes: {}
    )

    rows = service.valuations(account["id"])["positions"]
    priced = [row for row in rows if row["market_value"] is not None]
    unpriced = [row for row in rows if row["market_value"] is None]

    assert [row["code"] for row in unpriced] == ["sz.000002"]
    assert unpriced[0]["weight"] is None
    assert unpriced[0]["asset_weight"] is None

    position_value = sum(row["market_value"] for row in priced)
    for row in priced:
        assert row["weight"] == pytest.approx(
            round(row["market_value"] / position_value * 100, 2)
        )
    assert sum(row["weight"] for row in priced) == pytest.approx(100, abs=0.05)
