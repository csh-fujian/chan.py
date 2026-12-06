"""组合存储契约（schema 隔离由 tests/conftest.py 负责）。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.portfolio import portfolio_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def test_account_crud(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)

    account = portfolio_store.create_account("测试账户", initial_cash=100000)
    assert isinstance(account["id"], int)
    assert account["name"] == "测试账户"
    assert account["market"] == "cn"
    assert account["base_currency"] == "CNY"
    assert account["initial_cash"] == pytest.approx(100000)
    assert isinstance(account["created_at"], int)

    accounts = portfolio_store.list_accounts()
    assert [a["id"] for a in accounts] == [account["id"]]
    assert portfolio_store.get_account(account["id"])["name"] == "测试账户"
    assert portfolio_store.get_account(999999) is None

    updated = portfolio_store.update_account(
        account["id"],
        {"name": "改名", "market": "hk", "initial_cash": 5000, "unknown": "ignored"},
    )
    assert updated["name"] == "改名"
    assert updated["market"] == "hk"
    assert updated["base_currency"] == "CNY"
    assert updated["initial_cash"] == pytest.approx(5000)
    assert "unknown" not in updated

    assert portfolio_store.update_account(999999, {"name": "x"}) is None

    assert portfolio_store.delete_account(account["id"]) is True
    assert portfolio_store.get_account(account["id"]) is None
    assert portfolio_store.delete_account(account["id"]) is False


def test_cash_entries_and_balance(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = portfolio_store.create_account("现金账户", initial_cash=100000)

    entry = portfolio_store.add_cash(
        account["id"], 5000, "2026-01-05", note="入金"
    )
    assert isinstance(entry["id"], int)
    assert entry["account_id"] == account["id"]
    assert entry["amount"] == pytest.approx(5000)
    assert entry["occurred_at"] == "2026-01-05"
    assert entry["note"] == "入金"
    assert isinstance(entry["created_at"], int)

    portfolio_store.add_cash(account["id"], -2000, "2026-01-06")

    entries = portfolio_store.list_cash(account["id"])
    assert [e["occurred_at"] for e in entries] == ["2026-01-05", "2026-01-06"]
    assert [e["amount"] for e in entries] == [
        pytest.approx(5000),
        pytest.approx(-2000),
    ]

    assert portfolio_store.cash_balance(account["id"]) == pytest.approx(103000)
    assert portfolio_store.cash_balance(999999) == pytest.approx(0.0)


def test_trade_crud_and_listing(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = portfolio_store.create_account("成交账户")

    trade = portfolio_store.add_trade(
        account["id"],
        "sh.600000",
        "buy",
        100,
        10.5,
        5,
        "2026-01-05",
        signal_event_id=42,
        note="建仓",
    )
    assert isinstance(trade["id"], int)
    assert trade["account_id"] == account["id"]
    assert trade["code"] == "sh.600000"
    assert trade["side"] == "buy"
    assert trade["qty"] == pytest.approx(100)
    assert trade["price"] == pytest.approx(10.5)
    assert trade["fee"] == pytest.approx(5)
    assert trade["traded_at"] == "2026-01-05"
    assert trade["signal_event_id"] == 42
    assert trade["note"] == "建仓"
    assert isinstance(trade["created_at"], int)

    second = portfolio_store.add_trade(
        account["id"], "sh.600000", "sell", 20, 12, 0, "2026-01-06"
    )

    trades = portfolio_store.list_trades(account["id"])
    assert [t["id"] for t in trades] == [trade["id"], second["id"]]
    assert [t["side"] for t in trades] == ["buy", "sell"]
    assert trades[1]["signal_event_id"] is None

    assert len(portfolio_store.list_trades(account["id"], limit=1)) == 1

    assert portfolio_store.delete_trade(trade["id"]) is True
    assert portfolio_store.delete_trade(trade["id"]) is False
    assert [t["id"] for t in portfolio_store.list_trades(account["id"])] == [
        second["id"]
    ]


def test_add_trades_bulk_malformed_row_does_not_open_connection(monkeypatch):
    def forbidden():
        raise AssertionError("malformed row 不应获取连接")

    monkeypatch.setattr(portfolio_store, "_get_pg_conn", forbidden)

    with pytest.raises(ValueError):
        portfolio_store.add_trades_bulk(
            1,
            [
                {
                    "code": "sh.600000",
                    "side": "buy",
                    "qty": "not-a-number",
                    "price": 10,
                    "fee": 0,
                    "traded_at": "2026-01-05",
                }
            ],
        )


def test_list_trades_returns_newest_limit_in_ascending_order(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = portfolio_store.create_account("最新成交账户")

    first = portfolio_store.add_trade(
        account["id"], "sh.600000", "buy", 100, 10, 0, "2026-01-05"
    )
    second = portfolio_store.add_trade(
        account["id"], "sh.600000", "sell", 20, 12, 0, "2026-01-06"
    )
    third = portfolio_store.add_trade(
        account["id"], "sh.600000", "buy", 50, 11, 0, "2026-01-07"
    )

    trades = portfolio_store.list_trades(account["id"], limit=2)

    # 最新 2 条（second/third），返回时仍按升序；最早的 first 被裁掉。
    assert [t["id"] for t in trades] == [second["id"], third["id"]]
    assert first["id"] not in [t["id"] for t in trades]
    assert [t["traded_at"] for t in trades] == ["2026-01-06", "2026-01-07"]


def test_replace_positions_is_idempotent(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = portfolio_store.create_account("持仓账户")

    assert (
        portfolio_store.replace_positions(
            account["id"],
            [
                {
                    "code": "sh.600000",
                    "qty": 100,
                    "avg_cost": 10.05,
                    "realized_pnl": 0,
                },
                {
                    "code": "sz.000001",
                    "qty": 50,
                    "avg_cost": 20.1234,
                    "realized_pnl": 12.34,
                },
            ],
        )
        == 2
    )

    rows = portfolio_store.list_positions(account["id"])
    assert [r["code"] for r in rows] == ["sh.600000", "sz.000001"]
    assert rows[1]["qty"] == pytest.approx(50)
    assert rows[1]["avg_cost"] == pytest.approx(20.1234)
    assert rows[1]["realized_pnl"] == pytest.approx(12.34)
    assert isinstance(rows[0]["updated_at"], int)

    assert (
        portfolio_store.replace_positions(
            account["id"],
            [
                {
                    "code": "sh.600000",
                    "qty": 10,
                    "avg_cost": 9,
                    "realized_pnl": -3,
                }
            ],
        )
        == 1
    )
    rows = portfolio_store.list_positions(account["id"])
    assert len(rows) == 1
    assert rows[0]["code"] == "sh.600000"
    assert rows[0]["qty"] == pytest.approx(10)
    assert rows[0]["realized_pnl"] == pytest.approx(-3)
    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM portfolio_position WHERE account_id = %s",
            (account["id"],),
        )
        assert cur.fetchone()[0] == 1

    assert portfolio_store.replace_positions(account["id"], []) == 0
    assert portfolio_store.list_positions(account["id"]) == []


def test_delete_account_cascades(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = portfolio_store.create_account("级联账户", initial_cash=1000)
    portfolio_store.add_cash(account["id"], 100, "2026-01-05")
    portfolio_store.add_trade(
        account["id"], "sh.600000", "buy", 100, 10, 0, "2026-01-05"
    )
    portfolio_store.replace_positions(
        account["id"],
        [{"code": "sh.600000", "qty": 100, "avg_cost": 10, "realized_pnl": 0}],
    )

    assert portfolio_store.delete_account(account["id"]) is True

    assert portfolio_store.list_cash(account["id"]) == []
    assert portfolio_store.list_trades(account["id"]) == []
    assert portfolio_store.list_positions(account["id"]) == []


def test_store_degrades_without_pg(monkeypatch):
    monkeypatch.setattr(portfolio_store, "_get_pg_conn", lambda: None)

    assert portfolio_store.is_available() is False
    assert portfolio_store.list_accounts() == []
    assert portfolio_store.get_account(1) is None
    assert portfolio_store.list_cash(1) == []
    assert portfolio_store.cash_balance(1) == pytest.approx(0.0)
    assert portfolio_store.list_trades(1) == []
    assert portfolio_store.list_positions(1) == []
    portfolio_store.ensure_tables()

    write_calls = [
        lambda: portfolio_store.create_account("x"),
        lambda: portfolio_store.update_account(1, {"name": "x"}),
        lambda: portfolio_store.delete_account(1),
        lambda: portfolio_store.add_cash(1, 100, "2026-01-05"),
        lambda: portfolio_store.add_trade(
            1, "sh.600000", "buy", 100, 10, 0, "2026-01-05"
        ),
        lambda: portfolio_store.delete_trade(1),
        lambda: portfolio_store.replace_positions(1, []),
    ]
    for call in write_calls:
        with pytest.raises(portfolio_store.StoreUnavailable):
            call()


def test_is_available_probes_and_closes(monkeypatch):
    class FakeConn:
        closed = False

        def close(self):
            self.closed = True

    conn = FakeConn()
    monkeypatch.setattr(portfolio_store, "_get_pg_conn", lambda: conn)

    assert portfolio_store.is_available() is True
    assert conn.closed is True
