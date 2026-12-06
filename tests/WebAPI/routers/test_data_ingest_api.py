"""手动灌数接口：权限、503、未知代码 422、并发 409 与参数透传。

DuckDB 代码表与任务管理器用替身：不触网、不写 PG、不起子进程。
"""

from __future__ import annotations

import pytest

from WebAPI.routers import data as data_router

pytestmark = pytest.mark.anyio

_EXISTING = ["sh.600000", "sz.000001"]


@pytest.fixture
def submitted(monkeypatch):
    """PG 可用 + DuckDB 有两个 K_DAY/QFQ 标的；记录 submit 的入参。"""
    captured: dict = {}

    async def fake_submit(kind, fn, params=None):
        captured["kind"] = kind
        captured["fn"] = fn
        captured["params"] = params
        return 42

    monkeypatch.setattr(data_router, "PG_DSN", "postgresql://unused")
    monkeypatch.setattr(data_router.task_store, "is_available", lambda: True)
    monkeypatch.setattr(
        data_router.eod, "_list_daily_codes", lambda: list(_EXISTING)
    )
    monkeypatch.setattr(
        data_router.task_store, "list_runs", lambda kind="", status="", limit=50: []
    )
    monkeypatch.setattr(data_router.task_manager, "submit", fake_submit)
    return captured


async def test_ingest_requires_menu_data(client, viewer_header):
    resp = await client.post(
        "/api/data/ingest", json={"codes": []}, headers=viewer_header
    )
    assert resp.status_code == 403


async def test_ingest_without_pg_returns_503(client, user_header, monkeypatch, submitted):
    monkeypatch.setattr(data_router, "PG_DSN", "")

    resp = await client.post("/api/data/ingest", json={}, headers=user_header)

    assert resp.status_code == 503
    assert "submit" not in submitted


async def test_ingest_without_duckdb_codes_returns_503(
    client, user_header, monkeypatch, submitted
):
    monkeypatch.setattr(
        data_router.eod,
        "_list_daily_codes",
        lambda: {"skipped": "DuckDB 无 K_DAY/QFQ 股票"},
    )

    resp = await client.post("/api/data/ingest", json={}, headers=user_header)

    assert resp.status_code == 503
    assert "submit" not in submitted


async def test_ingest_unknown_codes_returns_422_without_task(
    client, user_header, submitted
):
    resp = await client.post(
        "/api/data/ingest",
        json={"codes": ["sh.600000", "sz.999999"]},
        headers=user_header,
    )

    assert resp.status_code == 422
    body = resp.json()
    assert body["unknown"] == ["sz.999999"]
    assert "submit" not in submitted


async def test_ingest_without_codes_uses_full_list(client, user_header, submitted):
    resp = await client.post("/api/data/ingest", json={}, headers=user_header)

    assert resp.status_code == 200
    assert resp.json() == {"task_run_id": 42}
    assert submitted["kind"] == "kl_ingest"
    # 空 codes 表示全量：run_kl_ingest 从 task params 读到空列表后回退全量
    assert submitted["params"] == {"codes": []}
    assert submitted["fn"] is data_router.eod.run_kl_ingest


async def test_ingest_normalizes_and_passes_codes(client, user_header, submitted):
    resp = await client.post(
        "/api/data/ingest",
        json={"codes": ["600000", "sz.000001"]},
        headers=user_header,
    )

    assert resp.status_code == 200
    assert submitted["fn"] is data_router.eod.run_kl_ingest
    assert submitted["params"] == {"codes": ["sh.600000", "sz.000001"]}


async def test_ingest_conflicts_when_kl_ingest_active(
    client, user_header, monkeypatch, submitted
):
    def fake_list_runs(kind="", status="", limit=50):
        if status == "running":
            return [{"id": 1, "kind": kind, "status": "running"}]
        return []

    monkeypatch.setattr(data_router.task_store, "list_runs", fake_list_runs)

    resp = await client.post("/api/data/ingest", json={}, headers=user_header)

    assert resp.status_code == 409
    assert "submit" not in submitted


async def test_ingest_conflicts_when_kl_ingest_queued(
    client, user_header, monkeypatch, submitted
):
    def fake_list_runs(kind="", status="", limit=50):
        if status == "queued":
            return [{"id": 2, "kind": kind, "status": "queued"}]
        return []

    monkeypatch.setattr(data_router.task_store, "list_runs", fake_list_runs)

    resp = await client.post("/api/data/ingest", json={}, headers=user_header)

    assert resp.status_code == 409
    assert "submit" not in submitted
