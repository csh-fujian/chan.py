"""复盘存储契约（schema 隔离由 tests/conftest.py 负责）。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.review import review_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")

_PAYLOAD = {
    "indices": [{"name": "上证指数", "price": 3000.0, "change_pct": 0.5}],
    "breadth": {"up": 3000, "down": 1500},
}


def test_upsert_review_overwrites_same_date_and_market(pg_conn, monkeypatch):
    use_pg(monkeypatch, review_store, pg_conn)

    first = review_store.upsert_review(
        "2026-12-01", "cn", _PAYLOAD, "旧复盘", False
    )
    assert isinstance(first["id"], int)
    assert first["trade_date"] == "2026-12-01"
    assert first["market"] == "cn"
    assert first["payload"] == _PAYLOAD
    assert first["markdown"] == "旧复盘"
    assert first["llm_used"] is False
    assert isinstance(first["created_at"], int)

    second = review_store.upsert_review(
        "2026-12-01",
        "cn",
        {"breadth": {"up": 1}},
        "新复盘",
        True,
    )
    assert second["id"] == first["id"]

    stored = review_store.get_review("2026-12-01", "cn")
    assert stored == second
    assert stored["payload"] == {"breadth": {"up": 1}}
    assert stored["markdown"] == "新复盘"
    assert stored["llm_used"] is True

    assert len(review_store.list_reviews()) == 1
    assert review_store.get_review("2026-12-02", "cn") is None


def test_list_reviews_filters_by_date_market_and_limit(pg_conn, monkeypatch):
    use_pg(monkeypatch, review_store, pg_conn)

    review_store.upsert_review("2026-11-30", "cn", {}, "a", False)
    review_store.upsert_review("2026-12-01", "cn", {}, "b", False)
    review_store.upsert_review("2026-12-02", "cn", {}, "c", False)
    review_store.upsert_review("2026-12-01", "hk", {}, "hk", False)

    assert [r["trade_date"] for r in review_store.list_reviews()] == [
        "2026-12-02",
        "2026-12-01",
        "2026-11-30",
    ]
    assert [
        r["trade_date"] for r in review_store.list_reviews(from_="2026-12-01")
    ] == ["2026-12-02", "2026-12-01"]
    assert [
        r["trade_date"] for r in review_store.list_reviews(to="2026-12-01")
    ] == ["2026-12-01", "2026-11-30"]
    assert [
        r["trade_date"]
        for r in review_store.list_reviews(
            from_="2026-12-01", to="2026-12-01"
        )
    ] == ["2026-12-01"]
    assert [
        r["market"] for r in review_store.list_reviews(market="hk")
    ] == ["hk"]
    assert [r["trade_date"] for r in review_store.list_reviews(limit=2)] == [
        "2026-12-02",
        "2026-12-01",
    ]


def test_upsert_sentiment_overwrites_same_date_and_market(pg_conn, monkeypatch):
    use_pg(monkeypatch, review_store, pg_conn)

    first = review_store.upsert_sentiment(
        "2026-12-01", "cn", {"up": 3000, "down": 1500}
    )
    assert first["trade_date"] == "2026-12-01"
    assert first["market"] == "cn"
    assert first["breadth"] == {"up": 3000, "down": 1500}
    assert isinstance(first["updated_at"], int)

    second = review_store.upsert_sentiment(
        "2026-12-01", "cn", {"up": 10, "down": 20}
    )
    assert second["breadth"] == {"up": 10, "down": 20}

    stored = review_store.get_sentiment("2026-12-01", "cn")
    assert stored == second
    assert review_store.get_sentiment("2026-12-02", "cn") is None

    other = review_store.upsert_sentiment("2026-12-01", "hk", {"up": 1})
    assert other["market"] == "hk"
    assert review_store.get_sentiment("2026-12-01", "cn")["market"] == "cn"
    assert review_store.get_sentiment("2026-12-01", "hk")["market"] == "hk"


def test_store_degrades_without_pg(monkeypatch):
    monkeypatch.setattr(review_store, "_get_pg_conn", lambda: None)

    assert review_store.is_available() is False
    assert review_store.get_review("2026-12-01") is None
    assert review_store.list_reviews() == []
    assert review_store.get_sentiment("2026-12-01") is None
    review_store.ensure_tables()

    with pytest.raises(review_store.StoreUnavailable):
        review_store.upsert_review("2026-12-01", "cn", {}, "", False)
    with pytest.raises(review_store.StoreUnavailable):
        review_store.upsert_sentiment("2026-12-01", "cn", {})


def test_is_available_probes_and_closes(monkeypatch):
    class FakeConn:
        closed = False

        def close(self):
            self.closed = True

    conn = FakeConn()
    monkeypatch.setattr(review_store, "_get_pg_conn", lambda: conn)

    assert review_store.is_available() is True
    assert conn.closed is True


def test_upsert_review_with_sentiment_writes_both_in_one_transaction(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, review_store, pg_conn)

    result = review_store.upsert_review_with_sentiment(
        "2026-12-03", "cn", _PAYLOAD, "合并写", True, {"up": 1}
    )

    assert result["review"]["trade_date"] == "2026-12-03"
    assert result["review"]["payload"] == _PAYLOAD
    assert result["review"]["markdown"] == "合并写"
    assert result["review"]["llm_used"] is True
    assert result["sentiment"]["breadth"] == {"up": 1}
    assert review_store.get_review("2026-12-03", "cn") == result["review"]
    assert review_store.get_sentiment("2026-12-03", "cn") == result["sentiment"]


def test_upsert_rejects_future_trade_date(pg_conn, monkeypatch):
    use_pg(monkeypatch, review_store, pg_conn)

    with pytest.raises(ValueError, match="未来日期"):
        review_store.upsert_review("2999-01-01", "cn", {}, "未来", False)

    with pytest.raises(ValueError, match="未来日期"):
        review_store.upsert_review_with_sentiment(
            "2999-01-01", "cn", {}, "未来", False, {}
        )

    assert review_store.list_reviews() == []
