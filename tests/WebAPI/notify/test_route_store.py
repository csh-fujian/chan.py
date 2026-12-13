"""notify_route / notify_delivery 的 PG 契约（schema 隔离由 pg_conn/use_pg 负责）。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.notify import route_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def test_ensure_tables_seeds_default_routes_idempotently(pg_conn, monkeypatch):
    use_pg(monkeypatch, route_store, pg_conn)
    route_store.ensure_tables()
    route_store.ensure_tables()  # 幂等：不重复插入

    routes = {r["event_type"]: r for r in route_store.list_routes()}

    assert set(routes) == set(route_store.EVENT_TYPES)
    assert routes["signal.new_bsp"]["channels"] == ["in_app"]
    assert routes["signal.new_pattern"]["channels"] == ["in_app"]
    assert routes["signal.new_strategy"]["channels"] == ["in_app"]
    assert routes["alert.triggered"]["channels"] == ["in_app", "wecom_bot"]
    assert routes["task.failed"]["channels"] == ["in_app"]
    assert routes["task.failed"]["min_role"] == "trader"
    assert routes["review.daily"]["channels"] == ["in_app", "wecom_webhook"]
    assert routes["system.data_source_down"]["channels"] == [
        "in_app",
        "wecom_webhook",
    ]
    # Phase 4 Task 4.5：3 个本阶段新增 + Phase 3 已登记未接路由的 2 个。
    for event_type in (
        "prediction.market_sentiment",
        "prediction.sector_flow",
        "prediction.sector_mainline",
        "prediction.sector_ebb",
        "prediction.sector_divergence",
    ):
        assert routes[event_type]["channels"] == ["in_app", "wecom_webhook"]
        assert routes[event_type]["min_role"] == "viewer"
    assert all(r["enabled"] for r in routes.values())
    assert isinstance(routes["alert.triggered"]["created_at"], int)


def test_upsert_route_updates_existing_and_inserts_new(pg_conn, monkeypatch):
    use_pg(monkeypatch, route_store, pg_conn)
    route_store.ensure_tables()

    updated = route_store.upsert_route("alert.triggered", ["in_app"], "trader", False)
    assert updated["channels"] == ["in_app"]
    assert updated["min_role"] == "trader"
    assert updated["enabled"] is False
    assert route_store.get_route("alert.triggered")["enabled"] is False

    created = route_store.upsert_route("custom.event", ["email"], "admin", True)
    assert created["event_type"] == "custom.event"
    assert route_store.get_route("custom.event")["channels"] == ["email"]


def test_upsert_route_rejects_unknown_min_role(pg_conn, monkeypatch):
    use_pg(monkeypatch, route_store, pg_conn)

    with pytest.raises(ValueError, match="min_role"):
        route_store.upsert_route("task.failed", ["in_app"], "root", True)


def test_get_route_falls_back_to_seed_defaults(pg_conn, monkeypatch):
    use_pg(monkeypatch, route_store, pg_conn)
    route_store.ensure_tables()

    with pg_conn.cursor() as cur:
        cur.execute("DELETE FROM notify_route WHERE event_type = 'task.failed'")

    fallback = route_store.get_route("task.failed")
    assert fallback["channels"] == ["in_app"]
    assert fallback["min_role"] == "trader"
    assert fallback["enabled"] is True

    unknown = route_store.get_route("unknown.event")
    assert unknown["enabled"] is False
    assert unknown["channels"] == []


def test_record_delivery_and_list_deliveries(pg_conn, monkeypatch):
    use_pg(monkeypatch, route_store, pg_conn)

    first = route_store.record_delivery(
        event_type="task.failed",
        event_key="eod:2026-12-05",
        task_id=3,
        channel="in_app",
        target="5",
        status="ok",
        error=None,
        latency_ms=12,
    )
    route_store.record_delivery(
        event_type="task.failed",
        event_key="eod:2026-12-05",
        task_id=3,
        channel="email",
        target="",
        status="failed",
        error="smtp failed",
        latency_ms=7,
    )

    assert isinstance(first["id"], int)
    assert isinstance(first["created_at"], int)
    assert first["event_key"] == "eod:2026-12-05"
    assert first["attempts"] == 1

    assert [r["channel"] for r in route_store.list_deliveries(channel="in_app")] == [
        "in_app"
    ]
    assert [
        r["channel"] for r in route_store.list_deliveries(status="failed")
    ] == ["email"]
    newest = route_store.list_deliveries(limit=1)
    assert [r["channel"] for r in newest] == ["email"]
    assert route_store.list_deliveries(limit=0) == []


def test_no_pg_degrades_to_memory_results(monkeypatch):
    monkeypatch.setattr(route_store, "_get_pg_conn", lambda: None)

    record = route_store.record_delivery(
        event_type="task.failed",
        channel="in_app",
        target="5",
        status="ok",
    )

    assert record["id"] is None
    assert record["status"] == "ok"
    assert route_store.list_routes() == []
    assert route_store.list_deliveries() == []
    assert route_store.get_route("task.failed")["channels"] == ["in_app"]


def test_has_ok_delivery_only_today(pg_conn, monkeypatch):
    use_pg(monkeypatch, route_store, pg_conn)
    key = "review.daily:cn:2026-12-06"

    assert route_store.has_ok_delivery(key) is False

    route_store.record_delivery(
        event_type="review.daily", event_key=key, channel="in_app", status="failed"
    )
    assert route_store.has_ok_delivery(key) is False

    route_store.record_delivery(
        event_type="review.daily", event_key=key, channel="in_app", status="ok"
    )
    assert route_store.has_ok_delivery(key) is True
    assert route_store.has_ok_delivery("review.daily:cn:other") is False

    # 昨天的成功记录不算今天；today_only=False 时可见。
    with pg_conn.cursor() as cur:
        cur.execute(
            "UPDATE notify_delivery SET created_at = NOW() - INTERVAL '2 days' "
            "WHERE event_key = %s",
            (key,),
        )
    assert route_store.has_ok_delivery(key) is False
    assert route_store.has_ok_delivery(key, today_only=False) is True


def test_event_key_index_exists_for_all_history_dedup(pg_conn, monkeypatch):
    """m1：has_ok_delivery(today_only=False) 按 event_key 查全部历史，需要索引。

    没有这条索引该查询会退化成全表扫描，且是每个事件扫一次（Phase 4.5 每天约
    200 个事件）。
    """
    use_pg(monkeypatch, route_store, pg_conn)
    route_store.ensure_tables()

    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT indexname FROM pg_indexes "
            "WHERE tablename = 'notify_delivery'"
        )
        names = {row[0] for row in cur.fetchall()}

    assert "idx_notify_delivery_event_key" in names
