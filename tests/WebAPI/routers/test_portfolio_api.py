"""组合接口契约：权限、无 PG 503、422/409 映射与端到端成交校验。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.portfolio import portfolio_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.anyio

PORTFOLIO_READ = {"is_admin": False, "role": "trader", "perms": ["menu:portfolio"]}
PORTFOLIO_WRITE = {
    "is_admin": False,
    "role": "trader",
    "perms": ["menu:portfolio", "portfolio:manage"],
}


def _pg_test(monkeypatch, pg_conn):
    use_pg(monkeypatch, portfolio_store, pg_conn)


async def test_read_requires_menu_permission(client, viewer_header):
    resp = await client.get("/api/portfolio/accounts", headers=viewer_header)
    assert resp.status_code == 403


async def test_write_requires_manage_permission(client, login):
    header = login(**PORTFOLIO_READ)
    resp = await client.post(
        "/api/portfolio/accounts", json={"name": "仅读"}, headers=header
    )
    assert resp.status_code == 403


async def test_write_without_pg_returns_503(client, login, monkeypatch):
    monkeypatch.setattr(portfolio_store, "PG_DSN", "")
    monkeypatch.setattr(portfolio_store, "is_available", lambda: False)
    header = login(is_admin=True)

    resp = await client.post(
        "/api/portfolio/accounts", json={"name": "无库"}, headers=header
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"


async def test_write_with_configured_unreachable_pg_returns_503(
    client, login, monkeypatch
):
    monkeypatch.setattr(
        portfolio_store, "PG_DSN", "postgresql://configured/db"
    )
    monkeypatch.setattr(portfolio_store, "is_available", lambda: False)
    header = login(is_admin=True)

    resp = await client.post(
        "/api/portfolio/accounts", json={"name": "不可达"}, headers=header
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库不可达"


async def test_reads_without_pg_return_empty(client, login, monkeypatch):
    monkeypatch.setattr(portfolio_store, "is_available", lambda: False)
    monkeypatch.setattr(portfolio_store, "_get_pg_conn", lambda: None)
    header = login(is_admin=True)

    assert (await client.get("/api/portfolio/accounts", headers=header)).json() == []
    assert (
        await client.get("/api/portfolio/accounts/1/trades", headers=header)
    ).json() == []
    assert (
        await client.get("/api/portfolio/accounts/1/cash", headers=header)
    ).json() == []

    body = (
        await client.get("/api/portfolio/accounts/1/positions", headers=header)
    ).json()
    assert body["positions"] == []
    assert body["summary"]["total_assets"] == pytest.approx(0)
    assert body["summary"]["position_count"] == 0


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
async def test_duplicate_account_via_api_returns_409(client, login, pg_conn, monkeypatch):
    _pg_test(monkeypatch, pg_conn)
    header = login(is_admin=True)

    first = await client.post(
        "/api/portfolio/accounts", json={"name": "接口重名"}, headers=header
    )
    assert first.status_code == 200

    second = await client.post(
        "/api/portfolio/accounts", json={"name": "接口重名"}, headers=header
    )
    assert second.status_code == 409


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
async def test_sell_exceeding_position_returns_422_without_write(
    client, login, pg_conn, monkeypatch
):
    _pg_test(monkeypatch, pg_conn)
    header = login(is_admin=True)

    created = await client.post(
        "/api/portfolio/accounts",
        json={"name": "接口账户", "initial_cash": 100000},
        headers=header,
    )
    assert created.status_code == 200
    account_id = created.json()["id"]

    buy = await client.post(
        f"/api/portfolio/accounts/{account_id}/trades",
        json={
            "code": "sh.600000",
            "side": "buy",
            "qty": 100,
            "price": 10,
            "fee": 0,
            "traded_at": "2026-01-05",
        },
        headers=header,
    )
    assert buy.status_code == 200

    oversell = await client.post(
        f"/api/portfolio/accounts/{account_id}/trades",
        json={
            "code": "sh.600000",
            "side": "sell",
            "qty": 150,
            "price": 12,
            "fee": 0,
            "traded_at": "2026-01-06",
        },
        headers=header,
    )
    assert oversell.status_code == 422

    trades = await client.get(
        f"/api/portfolio/accounts/{account_id}/trades", headers=header
    )
    assert trades.status_code == 200
    assert len(trades.json()) == 1
    assert trades.json()[0]["side"] == "buy"

    positions = await client.get(
        f"/api/portfolio/accounts/{account_id}/positions", headers=header
    )
    assert positions.status_code == 200
    body = positions.json()
    assert body["positions"][0]["qty"] == pytest.approx(100)
    assert set(body["summary"]) >= {
        "cash",
        "market_value",
        "total_assets",
        "total_pnl",
        "realized_pnl_total",
        "unrealized_pnl",
        "position_count",
    }


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
async def test_invalid_trade_returns_422(client, login, pg_conn, monkeypatch):
    _pg_test(monkeypatch, pg_conn)
    header = login(is_admin=True)

    created = await client.post(
        "/api/portfolio/accounts", json={"name": "非法成交"}, headers=header
    )
    account_id = created.json()["id"]

    resp = await client.post(
        f"/api/portfolio/accounts/{account_id}/trades",
        json={
            "code": "sh.600000",
            "side": "hold",
            "qty": 100,
            "price": 10,
            "traded_at": "2026-01-05",
        },
        headers=header,
    )
    assert resp.status_code == 422

    trades = await client.get(
        f"/api/portfolio/accounts/{account_id}/trades", headers=header
    )
    assert trades.json() == []
