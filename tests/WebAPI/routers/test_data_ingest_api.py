"""手动灌数接口：权限、503、未知代码 422、并发 409 与参数透传。

DuckDB 代码表与任务管理器用替身：不触网、不写 PG、不起子进程。
"""

from __future__ import annotations

import pytest

from WebAPI.routers import data as data_router
from WebAPI.tasks import eod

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
    monkeypatch.setattr(data_router.eod, "KL_INGEST_CONFIG", "")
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
    assert resp.json()["detail"] == "PG 未配置"
    assert "submit" not in submitted


async def test_ingest_pg_unreachable_returns_503(
    client, user_header, monkeypatch, submitted
):
    """有 DSN 但探测不可达 → 503 且文案与「未配置」区分。"""
    monkeypatch.setattr(data_router, "PG_DSN", "postgresql://unused")
    monkeypatch.setattr(data_router.task_store, "is_available", lambda: False)

    resp = await client.post("/api/data/ingest", json={}, headers=user_header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "PG 不可达"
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


async def test_ingest_empty_codes_list_uses_full_list(
    client, user_header, submitted, monkeypatch
):
    """前端默认提交 ``{"codes": []}``：等同省略，按全量建任务。"""
    seen: dict = {}

    def fake_run_kl_ingest(run_id, codes=None):
        seen.update(run_id=run_id, codes=codes)
        return {"returncode": 0}

    monkeypatch.setattr(eod, "run_kl_ingest", fake_run_kl_ingest)

    resp = await client.post(
        "/api/data/ingest", json={"codes": []}, headers=user_header
    )

    assert resp.status_code == 200
    assert resp.json() == {"task_run_id": 42}
    assert submitted["params"] == {"codes": []}

    # 任务函数收到空列表，由 run_kl_ingest 回退 DuckDB 全量。
    submitted["fn"](7)
    assert seen == {"run_id": 7, "codes": []}


async def test_ingest_without_codes_uses_full_list(
    client, user_header, monkeypatch, submitted
):
    seen: dict = {}

    def fake_run_kl_ingest(run_id, codes=None):
        seen.update(run_id=run_id, codes=codes)
        return {"returncode": 0}

    monkeypatch.setattr(data_router.eod, "run_kl_ingest", fake_run_kl_ingest)

    resp = await client.post("/api/data/ingest", json={}, headers=user_header)

    assert resp.status_code == 200
    assert resp.json() == {"task_run_id": 42}
    assert submitted["kind"] == "kl_ingest"
    # 空 codes 表示全量：任务函数收到空列表后回退 DuckDB 全量
    assert submitted["params"] == {"codes": []}
    submitted["fn"](7)
    assert seen == {"run_id": 7, "codes": []}


@pytest.mark.parametrize("codes", [[" "], ["", "  "], ["\t"]])
async def test_ingest_all_blank_codes_returns_422(
    client, user_header, submitted, codes
):
    """非空但归一后为空（全空白）不能当成全量，返回 422。"""
    resp = await client.post(
        "/api/data/ingest", json={"codes": codes}, headers=user_header
    )

    assert resp.status_code == 422
    assert resp.json() == {"detail": "codes 不能全为空白"}
    assert "submit" not in submitted


async def test_ingest_drops_blank_entries_when_some_valid(
    client, user_header, submitted
):
    """部分空白代码只丢弃空项，剩余有效代码照常灌数。"""
    resp = await client.post(
        "/api/data/ingest",
        json={"codes": [" ", "600000"]},
        headers=user_header,
    )

    assert resp.status_code == 200
    assert submitted["params"] == {"codes": ["sh.600000"]}


async def test_ingest_passes_codes_to_task_despite_pg_readback_failure(
    client, user_header, monkeypatch, submitted
):
    """子集代码直接闭包进任务：PG 回读失败也不会退化成全量。"""
    seen: dict = {}

    def fake_run_kl_ingest(run_id, codes=None):
        seen.update(run_id=run_id, codes=codes)
        return {"returncode": 0}

    def boom_get_run(rid):
        raise AssertionError("任务启动时不应回读 task_run 取 codes")

    monkeypatch.setattr(data_router.eod, "run_kl_ingest", fake_run_kl_ingest)
    monkeypatch.setattr(data_router.eod.task_store, "get_run", boom_get_run)

    resp = await client.post(
        "/api/data/ingest",
        json={"codes": ["600000", "sz.000001"]},
        headers=user_header,
    )

    assert resp.status_code == 200
    assert submitted["params"] == {"codes": ["sh.600000", "sz.000001"]}

    submitted["fn"](9)
    assert seen == {
        "run_id": 9,
        "codes": ["sh.600000", "sz.000001"],
    }


async def test_ingest_rejects_config_with_codes(
    client, user_header, monkeypatch, submitted
):
    """KL_INGEST_CONFIG 会忽略 codes，因此显式指定代码必须 409。"""
    monkeypatch.setattr(
        data_router.eod, "KL_INGEST_CONFIG", "Data/ingest_config.example.json"
    )

    resp = await client.post(
        "/api/data/ingest", json={"codes": ["600000"]}, headers=user_header
    )

    assert resp.status_code == 409
    assert "KL_INGEST_CONFIG 与手动指定代码不兼容" in resp.json()["detail"]
    assert "submit" not in submitted


async def test_ingest_allows_config_without_codes(
    client, user_header, monkeypatch, submitted
):
    """未指定代码时仍允许使用 KL_INGEST_CONFIG（定时/手动全量同口径）。"""
    monkeypatch.setattr(
        data_router.eod, "KL_INGEST_CONFIG", "Data/ingest_config.example.json"
    )

    resp = await client.post("/api/data/ingest", json={}, headers=user_header)

    assert resp.status_code == 200
    assert submitted["params"] == {"codes": []}


async def test_ingest_null_task_id_returns_503(
    client, user_header, monkeypatch, submitted
):
    async def null_submit(kind, fn, params=None):
        submitted["kind"] = kind
        return None

    monkeypatch.setattr(data_router.task_manager, "submit", null_submit)

    resp = await client.post("/api/data/ingest", json={}, headers=user_header)

    assert resp.status_code == 503


async def test_ingest_rejects_more_than_200_codes(
    client, user_header, submitted
):
    codes = [f"sz.{index:06d}" for index in range(1, 202)]

    resp = await client.post(
        "/api/data/ingest", json={"codes": codes}, headers=user_header
    )

    assert resp.status_code == 422
    assert "最多 200" in resp.json()["detail"]
    assert "submit" not in submitted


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
