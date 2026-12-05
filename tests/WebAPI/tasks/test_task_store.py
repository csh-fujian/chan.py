"""task_run 的 PG 持久化契约（schema 隔离由 conftest 的 pg_conn/use_pg 负责）。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.tasks import task_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def test_create_run_returns_incrementing_ids(pg_conn, monkeypatch):
    use_pg(monkeypatch, task_store, pg_conn)

    first = task_store.create_run("signal_sync", {"x": 1})
    second = task_store.create_run("signal_sync")

    assert isinstance(first, int)
    assert second > first
    assert task_store.get_run(first) == {
        "id": first,
        "kind": "signal_sync",
        "status": "queued",
        "progress": 0,
        "params": {"x": 1},
        "error": None,
        "started_at": None,
        "ended_at": None,
    }


def test_finish_run_sets_succeeded_and_timestamps(pg_conn, monkeypatch):
    use_pg(monkeypatch, task_store, pg_conn)

    run_id = task_store.create_run("outcome_eval")
    assert task_store.start_run(run_id) is True
    task_store.finish_run(run_id, "succeeded")

    run = task_store.get_run(run_id)
    assert run["status"] == "succeeded"
    assert isinstance(run["started_at"], int)
    assert isinstance(run["ended_at"], int)
    assert run["ended_at"] >= run["started_at"]
    assert run["error"] is None


def test_finish_run_records_error(pg_conn, monkeypatch):
    use_pg(monkeypatch, task_store, pg_conn)

    run_id = task_store.create_run("outcome_eval")
    task_store.start_run(run_id)
    task_store.finish_run(run_id, "failed", "RuntimeError('x')")

    assert task_store.get_run(run_id)["error"] == "RuntimeError('x')"


def test_cancel_run_only_queued(pg_conn, monkeypatch):
    use_pg(monkeypatch, task_store, pg_conn)

    queued = task_store.create_run("alert_eod")
    assert task_store.cancel_run(queued) is True
    assert task_store.get_run(queued)["status"] == "cancelled"
    # 已取消的不再是 queued，重复取消返回 False
    assert task_store.cancel_run(queued) is False

    running = task_store.create_run("alert_eod")
    assert task_store.start_run(running) is True
    assert task_store.cancel_run(running) is False
    assert task_store.get_run(running)["status"] == "running"


def test_start_run_returns_none_without_pg(monkeypatch):
    """PG 不可达时无法判断能否认领，返回 None（不是 False=已取消）。"""
    monkeypatch.setattr(task_store, "_get_pg_conn", lambda: None)

    assert task_store.start_run(1) is None


def test_set_progress_and_list_runs(pg_conn, monkeypatch):
    use_pg(monkeypatch, task_store, pg_conn)

    run_id = task_store.create_run("kl_ingest", {"k": "v"})
    task_store.set_progress(run_id, 42)

    assert task_store.get_run(run_id)["progress"] == 42
    assert [r["id"] for r in task_store.list_runs(kind="kl_ingest")] == [run_id]
    assert task_store.list_runs(kind="other") == []
    assert [r["id"] for r in task_store.list_runs(status="queued")] == [run_id]
    assert task_store.list_runs(limit=0) == []


def test_mark_stale_running_failed(pg_conn, monkeypatch):
    use_pg(monkeypatch, task_store, pg_conn)

    stale = task_store.create_run("signal_sync")
    task_store.start_run(stale)
    queued = task_store.create_run("signal_sync")
    done = task_store.create_run("signal_sync")
    task_store.start_run(done)
    task_store.finish_run(done, "succeeded")

    assert task_store.mark_stale_running_failed() == 1

    stale_run = task_store.get_run(stale)
    assert stale_run["status"] == "failed"
    assert stale_run["error"]
    assert stale_run["ended_at"] is not None
    assert task_store.get_run(queued)["status"] == "queued"
    assert task_store.get_run(done)["status"] == "succeeded"
