"""data_source_health 的 PG 持久化契约（schema 隔离由 conftest 负责）。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.data import health_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def _ms(value):
    return isinstance(value, int) and value > 1_600_000_000_000


def test_record_success_upserts_single_row_and_averages_latency(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, health_store, pg_conn)

    health_store.record_success("tencent", "quotes", 100)
    row = health_store.get_health("tencent", "quotes")

    assert row["provider"] == "tencent"
    assert row["api_name"] == "quotes"
    assert _ms(row["last_success_at"])
    assert row["last_failure_at"] is None
    assert row["consecutive_failures"] == 0
    assert row["avg_latency_ms"] == 100
    assert row["breaker_open_until"] is None
    assert row["last_error"] is None

    health_store.record_success("tencent", "quotes", 300)
    rows = health_store.list_health()

    assert len(rows) == 1
    assert rows[0]["consecutive_failures"] == 0
    assert rows[0]["avg_latency_ms"] == 200


def test_record_failure_increments_without_duplicating(pg_conn, monkeypatch):
    use_pg(monkeypatch, health_store, pg_conn)

    health_store.record_failure("tencent", "quotes", "boom", 10)
    health_store.record_failure("tencent", "quotes", RuntimeError("later"), 10)

    row = health_store.get_health("tencent", "quotes")

    assert _ms(row["last_failure_at"])
    assert row["last_success_at"] is None
    assert row["consecutive_failures"] == 2
    assert row["last_error"] == "later"
    assert len(health_store.list_health()) == 1


def test_success_after_failure_resets_counter(pg_conn, monkeypatch):
    use_pg(monkeypatch, health_store, pg_conn)

    health_store.record_failure("tencent", "quotes", "boom", 10)
    health_store.record_success("tencent", "quotes", 50)

    row = health_store.get_health("tencent", "quotes")

    assert row["consecutive_failures"] == 0
    assert _ms(row["last_success_at"])
    assert _ms(row["last_failure_at"])


def test_list_health_sorted_and_reset_breaker(pg_conn, monkeypatch):
    use_pg(monkeypatch, health_store, pg_conn)

    health_store.record_failure("sina", "quotes", "down", 10)
    health_store.record_success("tencent", "quotes", 20)
    with pg_conn.cursor() as cur:
        cur.execute(
            "UPDATE data_source_health "
            "SET breaker_open_until = NOW() + INTERVAL '5 minutes' "
            "WHERE provider = 'sina'"
        )

    rows = health_store.list_health()
    assert [row["provider"] for row in rows] == ["sina", "tencent"]
    assert _ms(health_store.get_health("sina", "quotes")["breaker_open_until"])

    assert health_store.reset_breaker("sina", "quotes") is True
    reset = health_store.get_health("sina", "quotes")
    assert reset["breaker_open_until"] is None
    assert reset["consecutive_failures"] == 0
    assert reset["last_error"] is None

    assert health_store.reset_breaker("missing", "quotes") is False


def test_record_success_clears_last_error_and_breaker(pg_conn, monkeypatch):
    use_pg(monkeypatch, health_store, pg_conn)

    health_store.record_failure(
        "tencent",
        "quotes",
        "boom",
        10,
        breaker_failures=1,
        breaker_until_ms=1_700_000_060_000,
    )
    assert health_store.get_health("tencent", "quotes")["last_error"] == "boom"

    health_store.record_success("tencent", "quotes", 50)

    row = health_store.get_health("tencent", "quotes")
    assert row["consecutive_failures"] == 0
    assert row["last_error"] is None
    assert row["breaker_open_until"] is None


def test_record_failure_arms_breaker_only_at_threshold(pg_conn, monkeypatch):
    use_pg(monkeypatch, health_store, pg_conn)
    until = 1_700_000_060_000

    health_store.record_failure(
        "tencent",
        "quotes",
        "boom",
        10,
        breaker_failures=2,
        breaker_until_ms=until,
    )
    assert health_store.get_health("tencent", "quotes")["breaker_open_until"] is None

    health_store.record_failure(
        "tencent",
        "quotes",
        "boom",
        10,
        breaker_failures=2,
        breaker_until_ms=until,
    )
    row = health_store.get_health("tencent", "quotes")
    assert row["consecutive_failures"] == 2
    assert row["breaker_open_until"] == until


def test_soft_failure_updates_error_without_affecting_breaker(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, health_store, pg_conn)

    health_store.record_failure(
        "tencent", "quotes", "empty result", 10, count_for_breaker=False
    )
    row = health_store.get_health("tencent", "quotes")
    assert _ms(row["last_failure_at"])
    assert row["last_error"] == "empty result"
    assert row["consecutive_failures"] == 0
    assert row["breaker_open_until"] is None

    # 硬失败照常计数；随后软失败只刷新时间与错误文本。
    health_store.record_failure("tencent", "quotes", "boom", 10)
    health_store.record_failure(
        "tencent", "quotes", "empty again", 10, count_for_breaker=False
    )
    row = health_store.get_health("tencent", "quotes")
    assert row["consecutive_failures"] == 1
    assert row["last_error"] == "empty again"
    assert row["breaker_open_until"] is None


def test_pg_unavailable_degrades_silently(monkeypatch):
    monkeypatch.setattr(health_store, "_get_pg_conn", lambda: None)

    health_store.ensure_tables()
    health_store.record_success("tencent", "quotes", 10)
    health_store.record_failure("tencent", "quotes", "boom", 10)

    assert health_store.list_health() == []
    assert health_store.get_health("tencent", "quotes") is None
    assert health_store.reset_breaker("tencent", "quotes") is False
