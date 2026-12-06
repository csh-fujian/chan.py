"""选股运行记录与结果表契约（schema 隔离由 conftest 负责）。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.screening import screener_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def _item(code: str, **over) -> dict:
    item = {
        "code": code,
        "name": f"股票{code[-2:]}",
        "industries": ["银行", "金融"],
        "price": 10.5,
        "change_pct": 1.2,
        "score": 80.0,
        "reasons": ["均线多头排列"],
        "signal_event_id": None,
    }
    item.update(over)
    return item


def test_create_get_and_finish_run(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)

    run_id = screener_store.create_run(
        "ma_trend", {"fast": 5}, "computed", "2026-12-05"
    )
    assert isinstance(run_id, int)

    run = screener_store.get_run(run_id)
    assert run["id"] == run_id
    assert run["strategy_key"] == "ma_trend"
    assert run["params"] == {"fast": 5}
    assert run["universe"] == "computed"
    assert run["as_of"] == "2026-12-05"
    assert run["status"] == "queued"
    assert run["item_count"] == 0
    assert run["error"] is None
    assert isinstance(run["created_at"], int)
    assert run["finished_at"] is None

    assert screener_store.finish_run(run_id, "succeeded", 12) is True

    run = screener_store.get_run(run_id)
    assert run["status"] == "succeeded"
    assert run["item_count"] == 12
    assert run["error"] is None
    assert isinstance(run["finished_at"], int)


def test_finish_run_records_error(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    run_id = screener_store.create_run("bsp_fresh", {}, "all", "2026-12-05")

    screener_store.finish_run(run_id, "failed", 0, "DuckDB 不可用")

    run = screener_store.get_run(run_id)
    assert run["status"] == "failed"
    assert run["error"] == "DuckDB 不可用"


def test_get_run_missing_returns_none(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    assert screener_store.get_run(999999) is None


def test_list_runs_newest_first(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    first = screener_store.create_run("ma_trend", {}, "computed", "2026-12-04")
    second = screener_store.create_run("bsp_fresh", {}, "computed", "2026-12-05")

    runs = screener_store.list_runs(limit=10)

    assert [r["id"] for r in runs[:2]] == [second, first]


def test_replace_items_is_idempotent_and_keeps_latest_snapshot(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    run_id = screener_store.create_run("ma_trend", {}, "computed", "2026-12-05")

    assert screener_store.replace_items(run_id, [_item("sz.000001"), _item("sz.000002")]) == 2

    assert screener_store.replace_items(
        run_id,
        [
            _item("sz.000002", score=90.0),
            _item("sz.000003", score=70.0),
        ],
    ) == 2

    items = screener_store.list_items(run_id)
    assert [i["code"] for i in items] == ["sz.000002", "sz.000003"]
    assert items[0]["score"] == pytest.approx(90.0)
    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM screening_item WHERE run_id = %s", (run_id,))
        assert cur.fetchone()[0] == 2


def test_replace_items_dedupes_same_code(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    run_id = screener_store.create_run("ma_trend", {}, "computed", "2026-12-05")

    assert screener_store.replace_items(
        run_id, [_item("sz.000001", score=60.0), _item("sz.000001", score=90.0)]
    ) == 1
    items = screener_store.list_items(run_id)
    assert len(items) == 1
    assert items[0]["score"] == pytest.approx(90.0)


def test_list_items_orders_by_score_and_decodes_json(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    run_id = screener_store.create_run("ma_trend", {}, "computed", "2026-12-05")
    screener_store.replace_items(
        run_id,
        [
            _item("sz.000001", score=70.0, reasons=["理由A", "理由B"]),
            _item("sz.000002", score=95.0, industries=["半导体"]),
            _item("sz.000003", score=None),
        ],
    )

    items = screener_store.list_items(run_id)

    assert [i["code"] for i in items] == ["sz.000002", "sz.000001", "sz.000003"]
    assert items[0]["industries"] == ["半导体"]
    assert items[1]["reasons"] == ["理由A", "理由B"]
    assert items[2]["score"] is None
    assert items[0]["name"].startswith("股票")


def test_finish_run_missing_returns_false(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    assert screener_store.finish_run(999999, "failed", 0, "x") is False


def test_store_degrades_without_pg(monkeypatch):
    monkeypatch.setattr(screener_store, "_get_pg_conn", lambda: None)

    assert screener_store.create_run("ma_trend", {}, "computed", "2026-12-05") is None
    assert screener_store.get_run(1) is None
    assert screener_store.list_runs() == []
    assert screener_store.replace_items(1, []) == 0
    assert screener_store.list_items(1) == []
    assert screener_store.finish_run(1, "failed", 0) is False
    assert screener_store.set_task_run_id(1, 2) is False
    assert screener_store.set_running(1) is False
    assert screener_store.reconcile_stale_runs() == 0
    assert screener_store.is_available() is False
    screener_store.ensure_tables()


def test_is_available_probes_and_closes(monkeypatch):
    class FakeConn:
        closed = False

        def close(self):
            self.closed = True

    conn = FakeConn()
    monkeypatch.setattr(screener_store, "_get_pg_conn", lambda: conn)

    assert screener_store.is_available() is True
    assert conn.closed is True


def test_set_task_run_id_and_set_running(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    run_id = screener_store.create_run("ma_trend", {}, "computed", "2026-12-05")

    assert screener_store.set_task_run_id(run_id, 77) is True
    assert screener_store.get_run(run_id)["task_run_id"] == 77

    assert screener_store.set_running(run_id) is True
    run = screener_store.get_run(run_id)
    assert run["status"] == "running"
    assert run["finished_at"] is None
    # 已 running 不再是 queued：幂等返回 False。
    assert screener_store.set_running(run_id) is False


def test_reconcile_queued_run_to_terminal_task_status(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    run_id = screener_store.create_run(
        "ma_trend", {}, "computed", "2026-12-05", task_run_id=5
    )
    monkeypatch.setattr(
        screener_store.task_store,
        "get_run",
        lambda task_run_id: {"status": "failed", "error": "runner boom"},
    )

    assert screener_store.reconcile_stale_runs() == 1

    run = screener_store.get_run(run_id)
    assert run["status"] == "failed"
    assert run["error"] == "runner boom"
    assert isinstance(run["finished_at"], int)


def test_reconcile_missing_task_marks_run_failed(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    run_id = screener_store.create_run(
        "ma_trend", {}, "computed", "2026-12-05", task_run_id=9
    )
    monkeypatch.setattr(screener_store.task_store, "get_run", lambda task_run_id: None)

    assert screener_store.reconcile_stale_runs() == 1

    run = screener_store.get_run(run_id)
    assert run["status"] == "failed"
    assert run["error"] == "task lost"


def test_reconcile_leaves_untracked_or_running_task_alone(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    untracked = screener_store.create_run(
        "ma_trend", {}, "computed", "2026-12-05"
    )
    queued = screener_store.create_run(
        "ma_trend", {}, "computed", "2026-12-05", task_run_id=11
    )
    monkeypatch.setattr(
        screener_store.task_store,
        "get_run",
        lambda task_run_id: {"status": "running", "error": None},
    )

    assert screener_store.reconcile_stale_runs() == 0
    assert screener_store.get_run(untracked)["status"] == "queued"
    assert screener_store.get_run(queued)["status"] == "queued"


def test_reconcile_run_only_touches_given_run(pg_conn, monkeypatch):
    use_pg(monkeypatch, screener_store, pg_conn)
    first = screener_store.create_run(
        "ma_trend", {}, "computed", "2026-12-05", task_run_id=5
    )
    second = screener_store.create_run(
        "ma_trend", {}, "computed", "2026-12-05", task_run_id=6
    )
    monkeypatch.setattr(
        screener_store.task_store,
        "get_run",
        lambda task_run_id: {"status": "failed", "error": "boom"},
    )

    assert screener_store.reconcile_run(first) == 1

    assert screener_store.get_run(first)["status"] == "failed"
    assert screener_store.get_run(second)["status"] == "queued"


def test_reconcile_succeeded_run_backfills_item_count(pg_conn, monkeypatch):
    """任务已 succeeded 但 runner 的 finish 写入丢失：从明细补齐 item_count。"""
    use_pg(monkeypatch, screener_store, pg_conn)
    run_id = screener_store.create_run(
        "ma_trend", {}, "computed", "2026-12-05", task_run_id=7
    )
    screener_store.replace_items(
        run_id, [_item("sz.000001"), _item("sz.000002")]
    )
    monkeypatch.setattr(
        screener_store.task_store,
        "get_run",
        lambda task_run_id: {"status": "succeeded", "error": None},
    )

    assert screener_store.reconcile_run(run_id) == 1

    run = screener_store.get_run(run_id)
    assert run["status"] == "succeeded"
    assert run["item_count"] == 2
    assert isinstance(run["finished_at"], int)
