"""TaskManager 的失败语义、并发上限与订阅契约。

task_store 用内存替身（`_FakeStore`），不依赖 PG；PG 侧的 SQL 行为由
`test_task_store.py` 覆盖。
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from WebAPI.tasks import task_manager as tm


class _FakeStore:
    """最小 task_store 替身：内存状态机 queued → running → succeeded/failed/cancelled。"""

    def __init__(self) -> None:
        self.runs: dict[int, dict] = {}
        self._next_id = 1

    def create_run(self, kind, params=None):
        run_id = self._next_id
        self._next_id += 1
        self.runs[run_id] = {
            "id": run_id,
            "kind": kind,
            "status": "queued",
            "progress": 0,
            "params": params or {},
            "error": None,
            "started_at": None,
            "ended_at": None,
        }
        return run_id

    def start_run(self, run_id):
        run = self.runs.get(run_id)
        if run is None or run["status"] != "queued":
            return False
        run.update(status="running", started_at=1)
        return True

    def set_progress(self, run_id, progress):
        run = self.runs.get(run_id)
        if run is not None:
            run["progress"] = progress

    def finish_run(self, run_id, status, error=None):
        run = self.runs.get(run_id)
        if run is not None:
            run.update(status=status, error=error, ended_at=2)

    def mark_stale_running_failed(self):
        return 0

    def list_runs(self, kind="", status="", limit=50):
        rows = [
            run
            for run in self.runs.values()
            if (not kind or run["kind"] == kind)
            and (not status or run["status"] == status)
        ]
        rows.sort(key=lambda run: run["id"], reverse=True)
        return [dict(run) for run in rows[:limit]]

    def get_run(self, run_id):
        run = self.runs.get(run_id)
        return dict(run) if run is not None else None

    def cancel_run(self, run_id):
        run = self.runs.get(run_id)
        if run is None or run["status"] != "queued":
            return False
        run.update(status="cancelled", ended_at=2)
        return True


@pytest.fixture
def fake_store(monkeypatch):
    store = _FakeStore()
    for name in (
        "create_run",
        "start_run",
        "set_progress",
        "finish_run",
        "mark_stale_running_failed",
        "list_runs",
        "get_run",
        "cancel_run",
    ):
        monkeypatch.setattr(tm.task_store, name, getattr(store, name))
    return store


@pytest.fixture(autouse=True)
def _clean_subscribers():
    """订阅者列表是模块级状态，测试前后都清空，避免跨用例串扰。"""
    tm._subscribers.clear()
    yield
    tm._subscribers.clear()


def _never(*args, **kwargs):
    raise AssertionError("无 PG 时不应调用 task_store")


def _run_submitted_job(monkeypatch, claim):
    """提交一个任务并等待其执行完毕；返回 (run_id, 实际执行到的 run_id 列表)。"""
    monkeypatch.setattr(tm.task_store, "start_run", claim)
    done = threading.Event()
    seen = []

    def job(run_id):
        seen.append(run_id)
        done.set()

    async def scenario():
        await tm.start()
        rid = await tm.submit("signal_sync", job)
        for _ in range(200):
            if done.is_set():
                break
            await asyncio.sleep(0.01)
        await tm.stop()
        return rid

    return asyncio.run(scenario()), seen


def test_record_marks_failed_and_reraises(monkeypatch):
    runs = {}
    monkeypatch.setattr(tm.task_store, "create_run", lambda kind, params=None: 1)
    monkeypatch.setattr(tm.task_store, "start_run", lambda rid: True)
    monkeypatch.setattr(
        tm.task_store,
        "finish_run",
        lambda rid, status, error=None: runs.update(status=status, error=error),
    )
    monkeypatch.setattr(tm.task_store, "get_run", lambda rid: None)

    def boom(run_id):
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        tm.record("signal_sync", boom)
    assert runs["status"] == "failed"
    assert "x" in runs["error"]


def test_record_marks_succeeded(fake_store):
    seen = []

    run = tm.record("signal_sync", lambda run_id: seen.append(run_id), {"x": 1})

    assert seen == [1]
    assert run["status"] == "succeeded"
    assert run["params"] == {"x": 1}
    assert fake_store.runs[1]["status"] == "succeeded"


def test_record_marks_skipped_when_result_says_so(fake_store):
    """任务函数返回 {"skipped": 原因} → 终态 skipped、原因落 error。"""
    run = tm.record("kl_ingest", lambda run_id: {"skipped": "DuckDB 无标的"})

    assert run["status"] == "skipped"
    assert run["error"] == "DuckDB 无标的"
    assert fake_store.runs[1]["status"] == "skipped"
    assert fake_store.runs[1]["error"] == "DuckDB 无标的"


@pytest.mark.parametrize("value", [0, False, 3])
def test_record_ignores_non_string_skipped_counts(fake_store, value):
    """`skipped` 是数量（run_eod 口径）时不能误判为任务级跳过。"""
    run = tm.record(
        "alert_eod", lambda run_id: {"evaluated": 2, "skipped": value}
    )

    assert run["status"] == "succeeded"
    assert run["error"] is None
    assert fake_store.runs[1]["status"] == "succeeded"


def test_record_marks_skipped_for_skipped_reason(fake_store):
    run = tm.record("kl_ingest", lambda run_id: {"skipped_reason": " 无数据 "})

    assert run["status"] == "skipped"
    assert run["error"] == "无数据"


def test_record_blank_string_skipped_is_success(fake_store):
    run = tm.record("kl_ingest", lambda run_id: {"skipped": "   "})

    assert run["status"] == "succeeded"
    assert fake_store.runs[1]["status"] == "succeeded"


def test_record_result_without_skipped_key_still_succeeds(fake_store):
    run = tm.record("kl_ingest", lambda run_id: {"returncode": 0})

    assert run["status"] == "succeeded"
    assert fake_store.runs[1]["status"] == "succeeded"


def test_record_without_pg_still_runs_fn(monkeypatch):
    monkeypatch.setattr(tm.task_store, "create_run", lambda kind, params=None: None)
    monkeypatch.setattr(tm.task_store, "start_run", _never)
    monkeypatch.setattr(tm.task_store, "finish_run", _never)

    seen = []
    run = tm.record("signal_sync", lambda run_id: seen.append(run_id))

    assert seen == [0]
    assert run["id"] is None
    assert run["status"] == "succeeded"


def test_start_marks_stale_running_failed(fake_store, monkeypatch):
    calls = []

    def mark_stale():
        calls.append(1)
        return 3

    monkeypatch.setattr(tm.task_store, "mark_stale_running_failed", mark_stale)

    async def scenario():
        await tm.start()
        await tm.stop()

    asyncio.run(scenario())
    assert calls == [1]


def test_submit_without_run_id_does_not_publish_or_enqueue(monkeypatch):
    """create_run 返回 None（无 PG）→ submit 返回 None，且不推送、不入队。"""
    published: list = []
    ensured: list = []
    executed: list = []

    monkeypatch.setattr(tm.task_store, "create_run", lambda kind, params=None: None)
    monkeypatch.setattr(tm, "_publish", lambda run_id: published.append(run_id))

    class FakeQueue:
        async def put(self, item):
            executed.append(item)

    monkeypatch.setattr(
        tm, "_ensure_runtime", lambda: ensured.append(1) or FakeQueue()
    )

    async def scenario():
        return await tm.submit("signal_sync", lambda run_id: executed.append(run_id))

    assert asyncio.run(scenario()) is None
    assert published == []
    assert ensured == []
    assert executed == []


def test_submit_returns_immediately_and_serializes_same_kind(fake_store):
    order = []
    release = threading.Event()
    first_running = threading.Event()
    second_started = threading.Event()

    def job(tag):
        def _run(run_id):
            order.append(("start", tag))
            if tag == 1:
                first_running.set()
                release.wait(timeout=5)
            else:
                second_started.set()
            order.append(("end", tag))

        return _run

    async def scenario():
        await tm.start()
        rid1 = await tm.submit("kl_ingest", job(1))
        rid2 = await tm.submit("kl_ingest", job(2))
        # 入队后立即返回 run id，此时第一个任务仍在执行
        assert (rid1, rid2) == (1, 2)
        for _ in range(200):
            if first_running.is_set():
                break
            await asyncio.sleep(0.01)
        assert first_running.is_set()
        assert not second_started.is_set()
        assert order == [("start", 1)]
        release.set()
        for _ in range(500):
            if len(order) == 4:
                break
            await asyncio.sleep(0.01)
        await tm.stop()

    asyncio.run(scenario())
    assert order == [("start", 1), ("end", 1), ("start", 2), ("end", 2)]


def test_submit_skips_run_cancelled_while_queued(fake_store):
    order = []
    release = threading.Event()
    first_running = threading.Event()

    def first(run_id):
        order.append("first")
        first_running.set()
        release.wait(timeout=5)

    def second(run_id):
        order.append("second")

    async def scenario():
        await tm.start()
        await tm.submit("signal_sync", first)
        rid = await tm.submit("signal_sync", second)
        assert fake_store.cancel_run(rid) is True
        for _ in range(200):
            if first_running.is_set():
                break
            await asyncio.sleep(0.01)
        assert first_running.is_set()
        release.set()
        for _ in range(500):
            if tm._queue.empty() and not tm._inflight:
                break
            await asyncio.sleep(0.01)
        await tm.stop()

    asyncio.run(scenario())
    assert order == ["first"]
    assert fake_store.runs[2]["status"] == "cancelled"


@pytest.mark.parametrize("status", ["failed", "succeeded"])
def test_submit_runs_when_claim_reports_non_cancelled_state(
    fake_store, monkeypatch, status
):
    """认领返回 False 但状态不是 cancelled（历史状态/竞态）时不能丢任务。"""

    def claim(run_id):
        fake_store.runs[run_id]["status"] = status
        return False

    rid, seen = _run_submitted_job(monkeypatch, claim)
    assert seen == [rid]


def test_submit_runs_when_claim_is_unknown(fake_store, monkeypatch):
    """PG 不可达（认领返回 None）时照常执行任务，只放弃台账。"""

    rid, seen = _run_submitted_job(monkeypatch, lambda run_id: None)
    assert seen == [rid]


def test_subscribe_receives_status_changes(fake_store):
    async def scenario():
        await tm.start()
        queue = tm.subscribe()
        tm.record("signal_sync", lambda run_id: None)
        await asyncio.sleep(0)
        statuses = []
        while not queue.empty():
            statuses.append(queue.get_nowait()["status"])
        tm.unsubscribe(queue)
        await tm.stop()
        return statuses

    assert asyncio.run(scenario()) == ["queued", "running", "succeeded"]


def test_unsubscribe_stops_delivery(fake_store):
    async def scenario():
        await tm.start()
        queue = tm.subscribe()
        tm.unsubscribe(queue)
        tm.record("signal_sync", lambda run_id: None)
        await asyncio.sleep(0)
        empty = queue.empty()
        await tm.stop()
        return empty

    assert asyncio.run(scenario()) is True


def test_subscriber_queue_is_bounded_and_keeps_newest():
    """非消费订阅者：队列不超过上限，且保留最新事件（丢最旧）。"""

    async def scenario():
        queue = tm.subscribe()
        overflow = 100
        for index in range(tm.SUBSCRIBER_QUEUE_SIZE + overflow):
            tm._fanout({"id": index, "status": "queued"})
        size = queue.qsize()
        ids = []
        while not queue.empty():
            ids.append(queue.get_nowait()["id"])
        tm.unsubscribe(queue)
        return size, ids

    size, ids = asyncio.run(scenario())
    assert size == tm.SUBSCRIBER_QUEUE_SIZE
    assert ids == list(range(100, tm.SUBSCRIBER_QUEUE_SIZE + 100))
