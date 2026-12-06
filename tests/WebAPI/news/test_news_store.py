"""新闻存储契约：去重、过滤、时间倒序、按代码分组（schema 隔离由 conftest 负责）。"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime

import pytest

from tests.conftest import use_pg
from WebAPI.news import news_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def _item(code: str = "sz.000001", title: str = "2025年年度报告", **over) -> dict:
    item = {
        "source": "eastmoney",
        "market": "cn",
        "code": code,
        "title": title,
        "url": f"https://example.com/{code}",
        "published_at": datetime(2026, 12, 5),
        "summary": title,
        "raw": {"名称": "平安银行"},
    }
    item.update(over)
    return item


def test_upsert_dedups_by_content_hash(pg_conn, monkeypatch):
    """同一 content_hash 二次 upsert 不增行。"""
    use_pg(monkeypatch, news_store, pg_conn)

    assert news_store.upsert_items([_item()]) == 1
    assert news_store.upsert_items([_item()]) == 0

    rows = news_store.list_news(code="sz.000001")
    assert len(rows) == 1
    row = rows[0]
    assert row["title"] == "2025年年度报告"
    assert row["source"] == "eastmoney"
    assert row["code"] == "sz.000001"
    assert row["summary"] == "2025年年度报告"
    assert row["raw"] == {"名称": "平安银行"}
    assert isinstance(row["published_at"], int)
    assert isinstance(row["created_at"], int)
    expected_hash = hashlib.sha1(
        "eastmoney|sz.000001|2025年年度报告|https://example.com/sz.000001".encode()
    ).hexdigest()
    assert row["content_hash"] == expected_hash


def test_upsert_sanitizes_nan_in_raw(pg_conn, monkeypatch):
    """DataFrame 的 NaN 必须转 null：PostgreSQL jsonb 拒绝 NaN 字面量。"""
    use_pg(monkeypatch, news_store, pg_conn)

    assert (
        news_store.upsert_items(
            [_item(raw={"名称": "平安银行", "缺失": float("nan")}, summary=float("nan"))]
        )
        == 1
    )
    row = news_store.list_news()[0]
    assert row["raw"] == {"名称": "平安银行", "缺失": None}
    assert row["summary"] is None


def test_upsert_skips_rows_without_title_but_keeps_global(pg_conn, monkeypatch):
    """全局来源（RSS）允许 code 为空；无标题行始终跳过。"""
    use_pg(monkeypatch, news_store, pg_conn)

    assert (
        news_store.upsert_items(
            [
                _item(code=""),
                _item(code="sz.000002", title="   "),
                _item(code="sz.000003"),
            ]
        )
        == 2
    )
    assert sorted(r["code"] for r in news_store.list_news()) == ["", "sz.000003"]


def test_upsert_dedups_within_batch(pg_conn, monkeypatch):
    use_pg(monkeypatch, news_store, pg_conn)

    assert news_store.upsert_items([_item(), _item()]) == 1
    assert len(news_store.list_news()) == 1


def test_list_news_filters_and_orders(pg_conn, monkeypatch):
    use_pg(monkeypatch, news_store, pg_conn)

    news_store.upsert_items(
        [
            _item(
                code="sz.000001",
                title="四日公告",
                url="u1",
                published_at=datetime(2026, 12, 4),
            ),
            _item(
                code="sz.000001",
                title="五日公告",
                url="u2",
                published_at=datetime(2026, 12, 5),
            ),
            _item(
                code="sh.600000",
                source="other",
                title="无时间公告",
                url="u3",
                published_at=None,
            ),
        ]
    )

    assert [r["title"] for r in news_store.list_news()] == [
        "五日公告",
        "四日公告",
        "无时间公告",  # NULLS LAST
    ]
    assert [r["title"] for r in news_store.list_news(code="sz.000001")] == [
        "五日公告",
        "四日公告",
    ]
    assert [r["title"] for r in news_store.list_news(source="other")] == [
        "无时间公告"
    ]
    assert [
        r["title"]
        for r in news_store.list_news(date_from="2026-12-04", date_to="2026-12-04")
    ] == ["四日公告"]
    assert news_store.list_news(date_from="2026-12-06") == []


def test_list_news_limit_is_clamped(pg_conn, monkeypatch):
    use_pg(monkeypatch, news_store, pg_conn)

    news_store.upsert_items(
        [
            _item(title="a", url="a", published_at=datetime(2026, 12, 1)),
            _item(title="b", url="b", published_at=datetime(2026, 12, 2)),
            _item(title="c", url="c", published_at=datetime(2026, 12, 3)),
        ]
    )

    assert len(news_store.list_news(limit=0)) == 1
    assert len(news_store.list_news(limit=2)) == 2
    assert len(news_store.list_news(limit=9999)) == 3


def test_latest_for_codes_groups_limits_and_orders(pg_conn, monkeypatch):
    use_pg(monkeypatch, news_store, pg_conn)

    news_store.upsert_items(
        [
            _item(code="sz.000001", title="a1", url="a1", published_at=datetime(2026, 12, 1)),
            _item(code="sz.000001", title="a3", url="a3", published_at=datetime(2026, 12, 3)),
            _item(code="sz.000001", title="a2", url="a2", published_at=datetime(2026, 12, 2)),
            _item(code="sh.600000", title="b1", url="b1", published_at=datetime(2026, 12, 4)),
        ]
    )

    grouped = news_store.latest_for_codes(
        ["sz.000001", "sh.600000", "sz.999999"], limit=2
    )

    assert set(grouped) == {"sz.000001", "sh.600000", "sz.999999"}
    assert [r["title"] for r in grouped["sz.000001"]] == ["a3", "a2"]
    assert [r["title"] for r in grouped["sh.600000"]] == ["b1"]
    assert grouped["sz.999999"] == []


def test_latest_for_codes_empty_input(pg_conn, monkeypatch):
    use_pg(monkeypatch, news_store, pg_conn)
    assert news_store.latest_for_codes([]) == {}


def test_pg_unavailable_reads_are_empty_and_writes_raise(monkeypatch):
    monkeypatch.setattr(news_store, "_get_pg_conn", lambda: None)
    with pytest.raises(news_store.StoreUnavailable):
        news_store.upsert_items([_item()])
    assert news_store.list_news() == []
    assert news_store.latest_for_codes(["sz.000001"]) == {"sz.000001": []}
    assert news_store.is_available() is False


def test_upsert_without_rows_does_not_touch_pg(monkeypatch):
    monkeypatch.setattr(
        news_store, "_get_pg_conn", lambda: pytest.fail("空列表不应触库")
    )
    assert news_store.upsert_items([]) == 0
    assert news_store.upsert_items([{"title": "  "}]) == 0


def test_is_available_probes_and_closes(monkeypatch):
    class FakeConn:
        closed = False

        def close(self):
            self.closed = True

    conn = FakeConn()
    monkeypatch.setattr(news_store, "_get_pg_conn", lambda: conn)

    assert news_store.is_available() is True
    assert conn.closed is True
