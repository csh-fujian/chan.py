# -*- coding: utf-8 -*-
"""买卖点列表默认排除细级别（5m / 15m）测试。

规则：`/api/bsp` 列表与 `/api/bsp/aggregate` 在未指定 kl_type 时默认不展示
5 分钟与 15 分钟级别买卖点；显式传 kl_type=5m/15m 时仍可查询；
`bsp_store.query_bsp` 默认参数保持全量（内部调用方不受影响）。

PG 用例需要 ``TEST_PG_DSN``，未设置时跳过（预期行为）。
"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI import bsp_store
from WebAPI.routers import bsp as bsp_router

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")
_pg_only = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")

pytestmark = pytest.mark.anyio

CODE = "sz.000001"


def _row(bsp_date="2026-12-01", bsp_type="1"):
    return (
        bsp_date, bsp_type, True, 10.0, f"{bsp_date} 15:00", True, "L4",
        False, None, None, 68, "较强", None, None,
    )


def _seed_minor_and_major(pg_conn, monkeypatch) -> None:
    use_pg(monkeypatch, bsp_store, pg_conn)
    bsp_store._ensure_tables()
    with pg_conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS stock "
            "(code VARCHAR PRIMARY KEY, name VARCHAR, name_py VARCHAR)"
        )
        cur.execute(
            "CREATE TABLE IF NOT EXISTS stock_industry ("
            "code VARCHAR NOT NULL, industry_name VARCHAR NOT NULL, "
            "rank INT NOT NULL DEFAULT 0, sector_type VARCHAR)"
        )
        cur.execute("INSERT INTO stock (code, name, name_py) VALUES (%s, '平安银行', 'payh')", (CODE,))
        cur.execute(
            "INSERT INTO stock_industry (code, industry_name, rank, sector_type) "
            "VALUES (%s, '银行', 0, NULL)",
            (CODE,),
        )
        for kl_type in ("5m", "15m", "30m", "D"):
            bsp_store._insert_bsp_rows(
                cur, CODE, kl_type, "NONE" if kl_type.endswith("m") else "QFQ",
                [_row("2026-12-01", "1")],
            )
    pg_conn.commit()


# ----------------------------------------------------------------------
# router 层（默认排除 + 显式周期可查 + 聚合同口径）
# ----------------------------------------------------------------------


@_pg_only
async def test_bsp_list_excludes_minor_by_default(pg_conn, monkeypatch, client):
    _seed_minor_and_major(pg_conn, monkeypatch)

    resp = await client.get("/api/bsp", params={"page": 1, "page_size": 20})

    assert resp.status_code == 200
    body = resp.json()
    kl_types = {row["kl_type"] for row in body["list"]}
    assert kl_types == {"30m", "D"}
    assert body["total"] == 2


@_pg_only
async def test_bsp_list_explicit_minor_kl_type_still_queryable(
    pg_conn, monkeypatch, client
):
    _seed_minor_and_major(pg_conn, monkeypatch)

    resp = await client.get(
        "/api/bsp", params={"page": 1, "page_size": 20, "kl_type": "5m"}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert [row["kl_type"] for row in body["list"]] == ["5m"]


@_pg_only
async def test_bsp_aggregate_excludes_minor_by_default(pg_conn, monkeypatch, client):
    _seed_minor_and_major(pg_conn, monkeypatch)

    resp = await client.get("/api/bsp/aggregate")

    assert resp.status_code == 200
    # 默认：仅 30m 与 D 计入行业聚合
    assert resp.json() == [{"industry": "银行", "count": 2}]

    resp_minor = await client.get("/api/bsp/aggregate", params={"kl_type": "15m"})
    assert resp_minor.status_code == 200
    assert resp_minor.json() == [{"industry": "银行", "count": 1}]


# ----------------------------------------------------------------------
# store 层：默认参数保持全量（内部调用方不受影响）
# ----------------------------------------------------------------------


@_pg_only
def test_query_bsp_store_default_keeps_minor(pg_conn, monkeypatch):
    _seed_minor_and_major(pg_conn, monkeypatch)

    res = bsp_store.query_bsp(page=1, page_size=20)

    assert {it["kl_type"] for it in res["items"]} == {"5m", "15m", "30m", "D"}
    assert res["total"] == 4

    res_excluded = bsp_store.query_bsp(page=1, page_size=20, exclude_minor=True)
    assert {it["kl_type"] for it in res_excluded["items"]} == {"30m", "D"}
    assert res_excluded["total"] == 2


@_pg_only
def test_query_bsp_aggregate_store_default_keeps_minor(pg_conn, monkeypatch):
    _seed_minor_and_major(pg_conn, monkeypatch)

    assert bsp_store.query_bsp_aggregate() == [{"industry": "银行", "count": 4}]
    assert bsp_store.query_bsp_aggregate(exclude_minor=True) == [
        {"industry": "银行", "count": 2}
    ]


# ----------------------------------------------------------------------
# 非 PG 用例：参数确实下传到 store（monkeypatch query_bsp）
# ----------------------------------------------------------------------


async def test_router_passes_exclude_minor_flag(client, monkeypatch):
    captured = {}

    def fake_query_bsp(**kwargs):
        captured.update(kwargs)
        return {"items": [], "total": 0, "page": kwargs["page"], "page_size": kwargs["page_size"]}

    monkeypatch.setattr(bsp_router, "query_bsp", fake_query_bsp)
    monkeypatch.setattr(bsp_router, "get_industries_for_codes", lambda codes: {})
    monkeypatch.setattr(bsp_router, "fetch_current_prices", lambda keys: {})

    resp = await client.get("/api/bsp", params={"page": 1, "page_size": 5})

    assert resp.status_code == 200
    assert captured["kl_type"] == ""
    assert captured["exclude_minor"] is True
