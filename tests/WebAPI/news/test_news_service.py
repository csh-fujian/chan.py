"""新闻采集服务契约：按天抓取、单日失败隔离、content_hash 公式（不触网）。"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta

import pytest

from WebAPI.data.base import ProviderError
from WebAPI.news import news_service


def _announcement(day: str, code: str = "sz.000001", title: str = "公告") -> dict:
    return {
        "source": "eastmoney",
        "market": "cn",
        "code": code,
        "title": title,
        "url": f"https://example.com/{day}/{code}",
        "published_at": datetime.fromisoformat(day),
        "summary": title,
        "raw": {"名称": "平安银行"},
    }


def test_refresh_isolates_failed_days(monkeypatch):
    today = date.today()
    failed = (today - timedelta(days=1)).isoformat()
    calls: list[tuple[str, list | None]] = []
    inserted: list[dict] = []

    def fake_fetch(day: str, codes=None):
        calls.append((day, codes))
        if day == failed:
            raise ProviderError("上游失败")
        return [_announcement(day)]

    monkeypatch.setattr(news_service.eastmoney, "fetch_announcements", fake_fetch)
    monkeypatch.setattr(
        news_service.news_store,
        "upsert_items",
        lambda items: (inserted.extend(items), len(items))[1],
    )

    result = news_service.refresh(["sz.000001"], days=3)

    assert result == {"fetched": 2, "inserted": 2, "failed_dates": [failed]}
    assert [day for day, _ in calls] == [
        today.isoformat(),
        failed,
        (today - timedelta(days=2)).isoformat(),
    ]
    assert all(codes == ["sz.000001"] for _, codes in calls)


def test_refresh_sets_content_hash_formula(monkeypatch):
    inserted: list[dict] = []

    monkeypatch.setattr(
        news_service.eastmoney,
        "fetch_announcements",
        lambda day, codes=None: [_announcement(day, title="中文标题")],
    )
    monkeypatch.setattr(
        news_service.news_store,
        "upsert_items",
        lambda items: (inserted.extend(items), len(items))[1],
    )

    result = news_service.refresh(None, days=1)

    assert result["inserted"] == 1
    expected = hashlib.sha1(
        "eastmoney|sz.000001|中文标题|"
        f"https://example.com/{date.today().isoformat()}/sz.000001".encode()
    ).hexdigest()
    assert inserted[0]["content_hash"] == expected


def test_refresh_empty_codes_skips_announcements_but_runs_rss(monkeypatch):
    def fail(*args, **kwargs):  # pragma: no cover - 不应被调用
        pytest.fail("空代码列表不应抓公告")

    rss_calls: list[str] = []

    monkeypatch.setattr(news_service.eastmoney, "fetch_announcements", fail)
    monkeypatch.setattr(news_service.search, "fetch", fail)
    monkeypatch.setattr(
        news_service.rss, "feeds", lambda: ["https://f.example/rss"]
    )
    monkeypatch.setattr(
        news_service.rss,
        "fetch",
        lambda url, limit=20: (rss_calls.append(url), [])[1],
    )
    monkeypatch.setattr(
        news_service.news_store, "upsert_items", lambda items: 0
    )

    assert news_service.refresh([], days=3) == {
        "fetched": 0,
        "inserted": 0,
        "failed_dates": [],
    }
    assert rss_calls == ["https://f.example/rss"]


def test_refresh_empty_results_do_not_raise(monkeypatch):
    monkeypatch.setattr(
        news_service.eastmoney,
        "fetch_announcements",
        lambda day, codes=None: [],
    )
    monkeypatch.setattr(news_service.news_store, "upsert_items", lambda items: 0)

    assert news_service.refresh(None, days=2) == {
        "fetched": 0,
        "inserted": 0,
        "failed_dates": [],
    }


def test_refresh_upsert_failure_marks_day_failed(monkeypatch):
    today = date.today().isoformat()

    monkeypatch.setattr(
        news_service.eastmoney,
        "fetch_announcements",
        lambda day, codes=None: [_announcement(day)],
    )

    def explode(items):
        raise RuntimeError("db down")

    monkeypatch.setattr(news_service.news_store, "upsert_items", explode)

    result = news_service.refresh(None, days=1)
    assert result["fetched"] == 0
    assert result["inserted"] == 0
    assert result["failed_dates"] == [today]


def test_refresh_negative_write_signal_marks_day_failed(monkeypatch):
    """upsert 以 -1 表示写失败时，服务层同样把当日记入 failed_dates（不抛出）。"""
    today = date.today().isoformat()
    monkeypatch.setattr(
        news_service.eastmoney,
        "fetch_announcements",
        lambda day, codes=None: [_announcement(day)],
    )
    monkeypatch.setattr(
        news_service.news_store,
        "upsert_items",
        lambda items: -1,
    )

    result = news_service.refresh(None, days=1)

    assert result == {"fetched": 0, "inserted": 0, "failed_dates": [today]}


def test_refresh_store_unavailable_does_not_raise(monkeypatch):
    today = date.today().isoformat()
    monkeypatch.setattr(
        news_service.eastmoney,
        "fetch_announcements",
        lambda day, codes=None: [_announcement(day)],
    )

    def unavailable(items):
        raise news_service.news_store.StoreUnavailable("db down")

    monkeypatch.setattr(news_service.news_store, "upsert_items", unavailable)

    result = news_service.refresh(None, days=1)

    assert result == {"fetched": 0, "inserted": 0, "failed_dates": [today]}


def test_refresh_days_is_at_least_one(monkeypatch):
    calls: list[str] = []

    def fake_fetch(day: str, codes=None):
        calls.append(day)
        return []

    monkeypatch.setattr(news_service.eastmoney, "fetch_announcements", fake_fetch)
    monkeypatch.setattr(news_service.news_store, "upsert_items", lambda items: 0)

    news_service.refresh(None, days=0)
    assert len(calls) == 1
