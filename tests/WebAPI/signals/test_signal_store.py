"""signal_event 台账的 PG 持久化契约（schema 隔离由 conftest 负责）。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.signals import signal_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def _row(key: str, **over) -> dict:
    row = {
        "kind": "bsp",
        "market": "cn",
        "code": "sz.000001",
        "kl_type": "K_DAY",
        "type": "1",
        "direction": "buy",
        "time_key": "2026-12-01 15:00",
        "dedup_key": key,
        "grade_score": 88.0,
        "payload": {"price": 10.0},
        "source_ref": "bsp_index",
    }
    row.update(over)
    return row


def test_is_empty_and_backfilled_insert(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)

    assert signal_store.is_empty() is True

    result = signal_store.upsert_many([_row("k1"), _row("k2")], backfilled=True)

    assert len(result["added"]) == 2
    assert result["updated"] == 0
    assert signal_store.is_empty() is False
    event = signal_store.get_event_by_key("k1")
    assert event["backfilled"] is True
    assert event["status"] == "active"
    assert event["market"] == "cn"
    assert event["payload"] == {"price": 10.0}
    assert isinstance(event["first_seen_at"], int)


def test_upsert_same_key_twice_keeps_one_row(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)

    first = signal_store.upsert_many([_row("k1")], backfilled=False)
    assert [e["dedup_key"] for e in first["added"]] == ["k1"]

    second = signal_store.upsert_many(
        [_row("k1", payload={"price": 12.0}, grade_score=99.0)], backfilled=False
    )

    assert second["added"] == []
    assert second["updated"] == 1
    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM signal_event")
        assert cur.fetchone()[0] == 1
    event = signal_store.get_event_by_key("k1")
    assert event["payload"] == {"price": 12.0}
    assert event["grade_score"] == 99.0
    assert event["backfilled"] is False


def test_reappearance_after_invalidation_revives_active(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)

    signal_store.upsert_many([_row("k1")], backfilled=False)
    assert signal_store.invalidate_missing("bsp", set()) == 1
    assert signal_store.get_event_by_key("k1")["status"] == "invalidated"

    again = signal_store.upsert_many([_row("k1", payload={"price": 11.0})],
                                     backfilled=False)

    # 来源重新出现：不新增事件，但复活为 active（不发通知）。
    assert again["added"] == []
    event = signal_store.get_event_by_key("k1")
    assert event["status"] == "active"
    assert event["payload"] == {"price": 11.0}
    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM signal_event")
        assert cur.fetchone()[0] == 1


def test_unchanged_rows_do_not_advance_last_seen_at(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)

    signal_store.upsert_many([_row("k1")], backfilled=False)
    with pg_conn.cursor() as cur:
        cur.execute(
            "UPDATE signal_event SET last_seen_at = "
            "TIMESTAMPTZ '2026-12-01 00:00:00+00' WHERE dedup_key = 'k1'"
        )
    before = signal_store.get_event_by_key("k1")["last_seen_at"]

    result = signal_store.upsert_many([_row("k1")], backfilled=False)

    assert result == {"added": [], "updated": 0}
    assert signal_store.get_event_by_key("k1")["last_seen_at"] == before


def test_invalidate_missing_only_affects_active_keys_of_kind(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)

    signal_store.upsert_many(
        [
            _row("keep"),
            _row("drop"),
            _row("p1", kind="pattern", source_ref="pattern_signal"),
        ],
        backfilled=False,
    )

    assert signal_store.active_keys("bsp") == {"keep", "drop"}
    assert signal_store.invalidate_missing("bsp", {"keep"}) == 1
    assert signal_store.active_keys("bsp") == {"keep"}
    assert signal_store.get_event_by_key("drop")["status"] == "invalidated"
    # 其它 kind 不受影响
    assert signal_store.get_event_by_key("p1")["status"] == "active"
    # 已失效的不重复计数
    assert signal_store.invalidate_missing("bsp", {"keep"}) == 0


def test_close_event_sets_closed_status(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)

    added = signal_store.upsert_many([_row("k1")], backfilled=False)["added"]
    event_id = added[0]["id"]

    assert signal_store.close_event(event_id) is True
    event = signal_store.get_event(event_id)
    assert event["status"] == "closed"
    assert isinstance(event["closed_at"], int)
    assert signal_store.close_event(event_id) is False


def test_list_events_filters_and_pages(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)

    signal_store.upsert_many(
        [
            _row("a", code="sz.000001"),
            _row("b", code="sh.600000"),
            _row("c", kind="pattern", code="sz.000001",
                 source_ref="pattern_signal", type="w_bottom"),
        ],
        backfilled=False,
    )

    page = signal_store.list_events(kind="bsp", page=1, page_size=1)
    assert page["total"] == 2
    assert len(page["items"]) == 1
    assert page["page"] == 1 and page["page_size"] == 1

    by_code = signal_store.list_events(code="sz.000001")
    assert {e["dedup_key"] for e in by_code["items"]} == {"a", "c"}

    by_score = signal_store.list_events(min_score=90)
    assert by_score["total"] == 0

    by_date = signal_store.list_events(date_from="2026-12-02")
    assert by_date["total"] == 0


def test_stats_returns_empty_without_outcome_table(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)

    signal_store.upsert_many([_row("k1")], backfilled=False)

    assert signal_store.stats() == []


def test_stats_grade_buckets_by_grade_score(pg_conn, monkeypatch):
    """group_by=grade：>=80 / 60-79 / <60 / 未评分 四桶，NULL 不并入 <60。"""
    use_pg(monkeypatch, signal_store, pg_conn)

    # 各桶条数刻意不同（4/3/2/1），让 ORDER BY total DESC 的顺序稳定可断言。
    specs = [
        ("g85a", 85.0),
        ("g85b", 85.0),
        ("g85c", 85.0),
        ("g85d", 85.0),
        ("g70a", 70.0),
        ("g70b", 70.0),
        ("g70c", 70.0),
        ("g40a", 40.0),
        ("g40b", 40.0),
        ("gnull", None),
    ]
    added = signal_store.upsert_many(
        [_row(key, grade_score=score) for key, score in specs],
        backfilled=False,
    )["added"]

    signal_store.upsert_outcomes(
        [
            {
                "signal_event_id": event["id"],
                "horizon": 1,
                "entry_date": "2026-12-02",
                "eval_date": "2026-12-03",
                "return_pct": 1.0,
                "excess_pct": 0.5,
                "status": "ok",
            }
            for event in added
        ]
    )

    rows = signal_store.stats(group_by="grade")

    assert [r["key"] for r in rows] == ["80+", "60-79", "<60", "未评分"]
    assert [r["total"] for r in rows] == [4, 3, 2, 1]
    assert [r["with_outcome"] for r in rows] == [4, 3, 2, 1]

    # type 分组保持原列语义（全部 bsp / 同类型），不受 grade 分支影响。
    by_type = signal_store.stats(group_by="type")
    assert [r["key"] for r in by_type] == ["1"]
    assert by_type[0]["total"] == 10


def test_upsert_kind_backfills_once_and_marks_state(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)

    assert signal_store.is_kind_backfilled("bsp") is False

    first = signal_store.upsert_kind([_row("k1")], "bsp")

    assert first["persisted"] is True
    assert first["backfilled"] is True
    assert [e["dedup_key"] for e in first["added"]] == ["k1"]
    assert signal_store.is_kind_backfilled("bsp") is True

    second = signal_store.upsert_kind([_row("k1"), _row("k2")], "bsp")

    assert second["backfilled"] is False
    assert [e["dedup_key"] for e in second["added"]] == ["k2"]
    # k1 内容未变被跳过：updated 只统计真正更新的行。
    assert second["updated"] == 0


def test_upsert_kind_first_empty_read_does_not_mark_backfilled(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, signal_store, pg_conn)

    result = signal_store.upsert_kind([], "pattern")

    assert result["persisted"] is True
    assert result["backfilled"] is False
    assert result["added"] == []
    # 首次读取为空：保持「等待首个数据」，不写回填水位。
    assert signal_store.is_kind_backfilled("pattern") is False

    again = signal_store.upsert_kind([_row("p1", kind="pattern")], "pattern")

    assert again["backfilled"] is True
    assert [e["dedup_key"] for e in again["added"]] == ["p1"]
    assert again["added"][0]["backfilled"] is True
    assert signal_store.is_kind_backfilled("pattern") is True


def test_store_degrades_without_pg(monkeypatch):
    monkeypatch.setattr(signal_store, "_get_pg_conn", lambda: None)

    assert signal_store.is_empty() is True
    assert signal_store.is_kind_backfilled("bsp") is False
    assert signal_store.upsert_many([_row("k1")], backfilled=True) == {
        "added": [],
        "updated": 0,
    }
    degraded = signal_store.upsert_kind([_row("k1")], "bsp")
    assert degraded["persisted"] is False
    assert degraded["added"] == []
    assert signal_store.active_keys("bsp") == set()
    assert signal_store.invalidate_missing("bsp", set()) == 0
    assert signal_store.list_events()["items"] == []
    assert signal_store.get_event(1) is None
    assert signal_store.get_event_by_key("k1") is None
    assert signal_store.close_event(1) is False


def test_stats_excludes_null_returns_from_win_rate(pg_conn, monkeypatch):
    """unfillable（return_pct=NULL）不计入 with_outcome / 胜率。"""
    use_pg(monkeypatch, signal_store, pg_conn)

    added = signal_store.upsert_many(
        [_row("ok", kind="bsp"), _row("unfillable", kind="bsp")],
        backfilled=False,
    )["added"]
    by_key = {event["dedup_key"]: event["id"] for event in added}
    signal_store.upsert_outcomes(
        [
            {
                "signal_event_id": by_key["ok"],
                "horizon": 1,
                "entry_date": "2026-12-02",
                "eval_date": "2026-12-03",
                "return_pct": 2.0,
                "status": "ok",
            },
            {
                "signal_event_id": by_key["unfillable"],
                "horizon": 1,
                "entry_date": "2026-12-02",
                "eval_date": "2026-12-03",
                "return_pct": None,
                "status": "unfillable",
            },
        ]
    )

    rows = signal_store.stats(group_by="type")

    assert len(rows) == 1
    assert rows[0]["total"] == 2
    assert rows[0]["with_outcome"] == 1
    assert rows[0]["win_rate"] == pytest.approx(1.0)
    assert rows[0]["avg_return_pct"] == pytest.approx(2.0)
