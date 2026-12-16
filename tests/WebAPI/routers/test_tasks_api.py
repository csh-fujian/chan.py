"""任务接口契约：登录可读、cancel 需 manage、SSE 首推最近记录并随订阅更新。"""

from __future__ import annotations

import asyncio

import pytest

from WebAPI.routers import tasks as tasks_router
from WebAPI.tasks import task_manager, task_store

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def _clean_subscribers():
    task_manager._subscribers.clear()
    yield
    task_manager._subscribers.clear()


async def test_tasks_list_requires_login(client):
    resp = await client.get("/api/tasks")
    assert resp.status_code == 401


async def test_tasks_list_available_to_any_logged_in_user(client, viewer_header, monkeypatch):
    seen: list[tuple] = []

    def fake_list(kind="", status="", limit=50):
        seen.append((kind, status, limit))
        return [{"id": 1, "kind": kind or "signal_sync", "status": "queued"}]

    monkeypatch.setattr(task_store, "list_runs", fake_list)

    resp = await client.get("/api/tasks?kind=signal_sync&limit=5", headers=viewer_header)

    assert resp.status_code == 200
    assert resp.json()[0]["id"] == 1
    assert seen == [("signal_sync", "", 5)]


async def test_cancel_requires_manage(client, viewer_header):
    resp = await client.post("/api/tasks/1/cancel", headers=viewer_header)
    assert resp.status_code == 403


async def test_cancel_allowed_with_manage_permission(client, login, monkeypatch):
    monkeypatch.setattr(tasks_router, "PG_DSN", "postgresql://test/db")
    monkeypatch.setattr(task_store, "is_available", lambda: True)
    monkeypatch.setattr(task_manager, "cancel", _async_return(True))

    header = login(is_admin=False, role="trader", perms=["manage"])
    resp = await client.post("/api/tasks/9/cancel", headers=header)

    assert resp.status_code == 200
    assert resp.json() == {"success": True}


async def test_cancel_without_pg_returns_503(client, login, monkeypatch):
    monkeypatch.setattr(tasks_router, "PG_DSN", "")
    called: list = []

    async def fake_cancel(run_id):
        called.append(run_id)
        return False

    monkeypatch.setattr(task_manager, "cancel", fake_cancel)

    header = login(is_admin=True)
    resp = await client.post("/api/tasks/9/cancel", headers=header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"
    assert called == []


async def test_cancel_unreachable_pg_returns_503(client, login, monkeypatch):
    monkeypatch.setattr(tasks_router, "PG_DSN", "postgresql://test/db")
    monkeypatch.setattr(task_store, "_get_pg_conn", lambda: None)
    called: list = []

    async def fake_cancel(run_id):
        called.append(run_id)
        return False

    monkeypatch.setattr(task_manager, "cancel", fake_cancel)

    header = login(is_admin=True)
    resp = await client.post("/api/tasks/9/cancel", headers=header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"
    assert called == []


async def test_task_manager_cancel_publishes_updated_run(monkeypatch):
    monkeypatch.setattr(task_store, "cancel_run", lambda run_id: True)
    monkeypatch.setattr(
        task_store,
        "get_run",
        lambda run_id: {"id": run_id, "status": "cancelled", "kind": "kl_ingest"},
    )
    queue = task_manager.subscribe()

    ok = await task_manager.cancel(9)

    assert ok is True
    assert queue.get_nowait()["status"] == "cancelled"


async def test_task_manager_cancel_does_not_publish_when_not_cancelled(monkeypatch):
    monkeypatch.setattr(task_store, "cancel_run", lambda run_id: False)
    monkeypatch.setattr(task_store, "get_run", lambda run_id: {"id": run_id})
    queue = task_manager.subscribe()

    ok = await task_manager.cancel(9)

    assert ok is False
    assert queue.empty()


async def test_task_stream_pushes_latest_then_updates(monkeypatch):
    monkeypatch.setattr(
        task_store,
        "list_runs",
        lambda *args, **kwargs: [{"id": 1, "status": "queued", "kind": "signal_sync"}],
    )
    queue = task_manager.subscribe()
    stream = tasks_router._stream_tasks(queue)

    first = await asyncio.wait_for(stream.__anext__(), timeout=2)
    assert first.startswith("event: task")
    assert '"id": 1' in first

    await queue.put({"id": 2, "status": "running", "kind": "signal_sync"})
    second = await asyncio.wait_for(stream.__anext__(), timeout=2)
    assert second.startswith("event: task")
    assert '"id": 2' in second

    await stream.aclose()
    assert queue not in task_manager._subscribers


def _async_return(value):
    async def _coro(*args, **kwargs):
        return value

    return _coro


async def test_watchdog_status_requires_login(client):
    resp = await client.get("/api/tasks/watchdog")
    assert resp.status_code == 401


async def test_watchdog_status_returns_snapshot(client, viewer_header, monkeypatch):
    from WebAPI.tasks import watchdog as watchdog_mod

    monkeypatch.setattr(
        watchdog_mod.watchdog,
        "get_status",
        lambda: {"enabled": True, "running": True, "patrol_count": 2, "loops": {}, "tasks": {}},
    )

    resp = await client.get("/api/tasks/watchdog", headers=viewer_header)
    assert resp.status_code == 200
    assert resp.json()["patrol_count"] == 2


async def test_watchdog_patrol_requires_manage_permission(client, viewer_header, login, monkeypatch):
    resp = await client.post("/api/tasks/watchdog/patrol", headers=viewer_header)
    assert resp.status_code == 403

    from WebAPI.tasks import watchdog as watchdog_mod

    monkeypatch.setattr(
        watchdog_mod.watchdog,
        "trigger_patrol",
        lambda: {"triggered": True, "already_running": False},
    )
    header = login(is_admin=False, role="trader", perms=["manage"])
    resp = await client.post("/api/tasks/watchdog/patrol", headers=header)
    assert resp.status_code == 200
    assert resp.json() == {"triggered": True, "already_running": False}
