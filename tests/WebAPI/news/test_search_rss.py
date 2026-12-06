"""可选搜索/RSS 提供者与新闻服务合并契约（全程不触网）。

覆盖：未配置搜索返回空、Bearer + POST 体、``results``/``web.results`` 兼容、
异常隔离；RSS 固定 XML 解析、坏源跳过、``NEWS_RSS_URLS`` 读取；``refresh``
只对前 10 个代码搜索、RSS 全局入库、各来源失败互不影响。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone

import pytest

from WebAPI.news import news_service
from WebAPI.news.providers import rss, search


class FakeResponse:
    def __init__(self, payload=None, content: bytes = b"", status_code: int = 200):
        self._payload = payload
        self.content = content
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


# ---- search ----


def test_search_unconfigured_returns_empty_without_request(monkeypatch):
    monkeypatch.delenv("NEWS_SEARCH_URL", raising=False)
    monkeypatch.delenv("NEWS_SEARCH_KEY", raising=False)
    monkeypatch.setattr(search.requests, "post", lambda *a, **k: pytest.fail("不应触网"))

    assert search.fetch("平安银行 公告") == []


def test_search_requires_both_url_and_key(monkeypatch):
    monkeypatch.setenv("NEWS_SEARCH_URL", "https://search.example/api")
    monkeypatch.delenv("NEWS_SEARCH_KEY", raising=False)
    monkeypatch.setattr(search.requests, "post", lambda *a, **k: pytest.fail("不应触网"))

    assert search.fetch("平安银行 公告") == []


def test_search_posts_query_with_bearer_and_maps_results(monkeypatch):
    monkeypatch.setenv("NEWS_SEARCH_URL", "https://search.example/api")
    monkeypatch.setenv("NEWS_SEARCH_KEY", "secret-key")
    captured: dict = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(
            {"url": url, "json": json, "headers": headers, "timeout": timeout}
        )
        return FakeResponse(
            {
                "results": [
                    {
                        "title": "平安银行年报",
                        "url": "https://example.com/a",
                        "snippet": "摘要",
                        "published_at": "2026-12-05T10:00:00",
                    }
                ]
            }
        )

    monkeypatch.setattr(search.requests, "post", fake_post)

    items = search.fetch("平安银行 公告", limit=3)

    assert captured["url"] == "https://search.example/api"
    assert captured["json"] == {"query": "平安银行 公告", "count": 3}
    assert captured["headers"]["Authorization"] == "Bearer secret-key"
    assert captured["timeout"] == 5
    assert items == [
        {
            "source": "search",
            "title": "平安银行年报",
            "url": "https://example.com/a",
            "summary": "摘要",
            "published_at": datetime(2026, 12, 5, 10, 0, 0),
            "raw": {
                "title": "平安银行年报",
                "url": "https://example.com/a",
                "snippet": "摘要",
                "published_at": "2026-12-05T10:00:00",
            },
        }
    ]


def test_search_accepts_web_results_shape(monkeypatch):
    monkeypatch.setenv("NEWS_SEARCH_URL", "https://search.example/api")
    monkeypatch.setenv("NEWS_SEARCH_KEY", "secret-key")
    monkeypatch.setattr(
        search.requests,
        "post",
        lambda *a, **k: FakeResponse(
            {"web": {"results": [{"title": "标题", "url": "u", "snippet": "s"}]}}
        ),
    )

    items = search.fetch("q")

    assert [item["title"] for item in items] == ["标题"]
    assert items[0]["published_at"] is None


def test_search_published_at_parses_iso_and_rfc(monkeypatch):
    monkeypatch.setenv("NEWS_SEARCH_URL", "https://search.example/api")
    monkeypatch.setenv("NEWS_SEARCH_KEY", "secret-key")
    monkeypatch.setattr(
        search.requests,
        "post",
        lambda *a, **k: FakeResponse(
            {
                "results": [
                    {
                        "title": "ISO",
                        "url": "u1",
                        "published_at": "2026-12-05T10:00:00Z",
                    },
                    {
                        "title": "RFC",
                        "url": "u2",
                        "published_at": "Fri, 05 Dec 2026 10:00:00 GMT",
                    },
                    {
                        "title": "invalid",
                        "url": "u3",
                        "published_at": "昨天",
                    },
                ]
            }
        ),
    )

    items = search.fetch("q")

    assert items[0]["published_at"] == datetime(
        2026, 12, 5, 10, 0, tzinfo=timezone.utc
    )
    assert items[1]["published_at"].astimezone(timezone.utc) == datetime(
        2026, 12, 5, 10, 0, tzinfo=timezone.utc
    )
    assert items[2]["published_at"] is None


def test_search_exception_returns_empty(monkeypatch):
    monkeypatch.setenv("NEWS_SEARCH_URL", "https://search.example/api")
    monkeypatch.setenv("NEWS_SEARCH_KEY", "secret-key")

    def boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(search.requests, "post", boom)

    assert search.fetch("q") == []


def test_search_invalid_json_returns_empty(monkeypatch):
    monkeypatch.setenv("NEWS_SEARCH_URL", "https://search.example/api")
    monkeypatch.setenv("NEWS_SEARCH_KEY", "secret-key")
    monkeypatch.setattr(
        search.requests,
        "post",
        lambda *a, **k: FakeResponse(ValueError("bad json")),
    )

    assert search.fetch("q") == []


def test_search_failure_log_hides_exception_text(monkeypatch, caplog):
    """日志只记异常类型：请求 URL/文本可能含 token，不得出现明文。"""
    monkeypatch.setenv("NEWS_SEARCH_URL", "https://search.example/api?token=supersecret")
    monkeypatch.setenv("NEWS_SEARCH_KEY", "secret-key")

    def boom(*args, **kwargs):
        raise RuntimeError("request to https://search.example/api?token=supersecret failed")

    monkeypatch.setattr(search.requests, "post", boom)

    with caplog.at_level(logging.WARNING, logger="news.search"):
        assert search.fetch("q") == []

    assert "supersecret" not in caplog.text
    assert "RuntimeError" in caplog.text


# ---- rss ----

_FIXED_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>财经快讯</title>
    <item>
      <title>标题一</title>
      <link>https://example.com/one</link>
      <pubDate>Fri, 05 Dec 2026 08:00:00 GMT</pubDate>
      <description>摘要一</description>
    </item>
    <item>
      <title>标题二</title>
      <link>https://example.com/two</link>
      <pubDate>Sat, 06 Dec 2026 09:30:00 GMT</pubDate>
      <description>摘要二</description>
    </item>
  </channel>
</rss>
"""


def test_rss_parses_fixed_xml(monkeypatch):
    captured: dict = {}

    def fake_get(url, timeout=None):
        captured.update({"url": url, "timeout": timeout})
        return FakeResponse(content=_FIXED_XML.encode("utf-8"))

    monkeypatch.setattr(rss.requests, "get", fake_get)

    items = rss.fetch("https://feeds.example.com/rss")

    assert captured == {"url": "https://feeds.example.com/rss", "timeout": 5}
    assert [item["title"] for item in items] == ["标题一", "标题二"]
    assert items[0]["url"] == "https://example.com/one"
    assert items[0]["summary"] == "摘要一"
    assert items[0]["source"] == "feeds.example.com"
    assert isinstance(items[0]["published_at"], datetime)
    assert items[0]["published_at"].year == 2026


def test_rss_respects_limit(monkeypatch):
    monkeypatch.setattr(
        rss.requests,
        "get",
        lambda *a, **k: FakeResponse(content=_FIXED_XML.encode("utf-8")),
    )

    assert len(rss.fetch("https://feeds.example.com/rss", limit=1)) == 1


def test_rss_malformed_xml_returns_empty(monkeypatch):
    monkeypatch.setattr(
        rss.requests,
        "get",
        lambda *a, **k: FakeResponse(content=b"<rss><channel>"),
    )

    assert rss.fetch("https://feeds.example.com/rss") == []


def test_rss_invalid_pubdate_is_none_without_dropping_item(monkeypatch):
    xml = """<?xml version="1.0"?><rss version="2.0"><channel>
      <item><title>坏日期</title><link>u1</link><pubDate>not-a-date</pubDate></item>
      <item><title>好日期</title><link>u2</link>
        <pubDate>Fri, 05 Dec 2026 08:00:00 GMT</pubDate></item>
    </channel></rss>"""
    monkeypatch.setattr(
        rss.requests, "get", lambda *a, **k: FakeResponse(content=xml.encode("utf-8"))
    )

    items = rss.fetch("https://feeds.example.com/rss")

    assert [item["title"] for item in items] == ["坏日期", "好日期"]
    assert items[0]["published_at"] is None
    assert isinstance(items[1]["published_at"], datetime)


def test_rss_failure_log_hides_url_token(monkeypatch, caplog):
    url = "https://feeds.example.com/rss?token=supersecret"

    def boom(*args, **kwargs):
        raise RuntimeError(f"request failed for {url}")

    monkeypatch.setattr(rss.requests, "get", boom)

    with caplog.at_level(logging.WARNING, logger="news.rss"):
        assert rss.fetch(url) == []

    assert "supersecret" not in caplog.text
    assert "feeds.example.com" in caplog.text


def test_rss_request_failure_returns_empty(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("timeout")

    monkeypatch.setattr(rss.requests, "get", boom)

    assert rss.fetch("https://feeds.example.com/rss") == []


def test_rss_feeds_reads_comma_separated_env(monkeypatch):
    monkeypatch.setenv(
        "NEWS_RSS_URLS", " https://a.example/rss , ,https://b.example/rss "
    )

    assert rss.feeds() == ["https://a.example/rss", "https://b.example/rss"]


def test_rss_feeds_empty_when_unset(monkeypatch):
    monkeypatch.delenv("NEWS_RSS_URLS", raising=False)

    assert rss.feeds() == []


# ---- news_service 合并 ----


def _announcement(day: str, code: str = "sz.000001", title: str = "公告") -> dict:
    return {
        "source": "eastmoney",
        "market": "cn",
        "code": code,
        "title": title,
        "url": f"https://example.com/{day}/{code}",
        "published_at": datetime.fromisoformat(day),
        "summary": title,
        "raw": {},
    }


def test_refresh_searches_only_first_ten_codes(monkeypatch):
    queries: list[str] = []

    monkeypatch.setattr(
        news_service.eastmoney, "fetch_announcements", lambda day, codes=None: []
    )
    monkeypatch.setattr(
        news_service.search,
        "fetch",
        lambda query, limit=10: (queries.append(query), [])[1],
    )
    monkeypatch.setattr(news_service.rss, "feeds", lambda: [])
    monkeypatch.setattr(news_service.news_store, "upsert_items", lambda items: 0)

    codes = [f"sz.{index:06d}" for index in range(1, 13)]
    news_service.refresh(codes, days=1)

    assert len(queries) == 10
    assert queries[0] == "sz.000001 公告"
    assert queries[-1] == "sz.000010 公告"


def test_refresh_stores_rss_as_global_news(monkeypatch):
    captured: list[dict] = []

    monkeypatch.setattr(
        news_service.eastmoney, "fetch_announcements", lambda day, codes=None: []
    )
    monkeypatch.setattr(news_service.rss, "feeds", lambda: ["https://f.example/rss"])
    monkeypatch.setattr(
        news_service.rss,
        "fetch",
        lambda url, limit=20: [
            {
                "source": "f.example",
                "title": "全球快讯",
                "url": "https://f.example/1",
                "summary": "内容",
                "published_at": None,
            }
        ],
    )
    monkeypatch.setattr(
        news_service.news_store,
        "upsert_items",
        lambda items: (captured.extend(items), len(items))[1],
    )

    result = news_service.refresh(None, days=1)

    assert result == {"fetched": 1, "inserted": 1, "failed_dates": []}
    assert captured[0]["code"] == ""
    assert captured[0]["source"] == "f.example"


def test_refresh_search_and_rss_failures_are_isolated(monkeypatch):
    monkeypatch.setattr(
        news_service.eastmoney,
        "fetch_announcements",
        lambda day, codes=None: [_announcement(day)],
    )

    def search_boom(*args, **kwargs):
        raise RuntimeError("search down")

    def rss_boom(*args, **kwargs):
        raise RuntimeError("rss down")

    monkeypatch.setattr(news_service.search, "fetch", search_boom)
    monkeypatch.setattr(news_service.rss, "feeds", lambda: ["https://f.example/rss"])
    monkeypatch.setattr(news_service.rss, "fetch", rss_boom)
    monkeypatch.setattr(
        news_service.news_store, "upsert_items", lambda items: len(items)
    )

    result = news_service.refresh(["sz.000001"], days=1)

    assert result == {"fetched": 1, "inserted": 1, "failed_dates": []}


def test_search_runs_once_per_code_per_day(monkeypatch):
    queries: list[str] = []

    monkeypatch.setattr(
        news_service.eastmoney, "fetch_announcements", lambda day, codes=None: []
    )
    monkeypatch.setattr(
        news_service.search,
        "fetch",
        lambda query, limit=10: (queries.append(query), [])[1],
    )
    monkeypatch.setattr(news_service.rss, "feeds", lambda: [])
    monkeypatch.setattr(news_service.news_store, "upsert_items", lambda items: 0)

    news_service.refresh(["sz.000001"], days=1)
    news_service.refresh(["sz.000001"], days=1)

    assert queries == ["sz.000001 公告"]


def test_search_cache_resets_on_new_day(monkeypatch):
    class FakeDate:
        current = date(2026, 12, 6)

        @classmethod
        def today(cls):
            return cls.current

    queries: list[str] = []

    monkeypatch.setattr(news_service, "date", FakeDate)
    monkeypatch.setattr(
        news_service.eastmoney, "fetch_announcements", lambda day, codes=None: []
    )
    monkeypatch.setattr(
        news_service.search,
        "fetch",
        lambda query, limit=10: (queries.append(query), [])[1],
    )
    monkeypatch.setattr(news_service.rss, "feeds", lambda: [])
    monkeypatch.setattr(news_service.news_store, "upsert_items", lambda items: 0)

    news_service.refresh(["sz.000001"], days=1)
    FakeDate.current = date(2026, 12, 7)
    news_service.refresh(["sz.000001"], days=1)

    assert queries == ["sz.000001 公告", "sz.000001 公告"]


def test_refresh_rss_failure_log_hides_url_token(monkeypatch, caplog):
    url = "https://feeds.example.com/rss?token=supersecret"

    monkeypatch.setattr(
        news_service.eastmoney, "fetch_announcements", lambda day, codes=None: []
    )
    monkeypatch.setattr(news_service.rss, "feeds", lambda: [url])

    def boom(*args, **kwargs):
        raise RuntimeError(f"rss failed for {url}")

    monkeypatch.setattr(news_service.rss, "fetch", boom)
    monkeypatch.setattr(news_service.news_store, "upsert_items", lambda items: 0)

    with caplog.at_level(logging.WARNING, logger="news.service"):
        news_service.refresh([], days=1)

    assert "supersecret" not in caplog.text
    assert "feeds.example.com" in caplog.text


def test_refresh_search_failure_log_hides_exception_text(monkeypatch, caplog):
    """服务层搜索异常日志同样只记类型，异常文本（可能含 token）不得出现。"""
    monkeypatch.setattr(
        news_service.eastmoney, "fetch_announcements", lambda day, codes=None: []
    )
    monkeypatch.setattr(news_service, "_SEARCH_DONE", set())
    monkeypatch.setattr(news_service, "_SEARCH_DONE_DATE", "")

    def boom(*args, **kwargs):
        raise RuntimeError("https://search.example/api?token=supersecret")

    monkeypatch.setattr(news_service.search, "fetch", boom)
    monkeypatch.setattr(news_service.rss, "feeds", lambda: [])
    monkeypatch.setattr(news_service.news_store, "upsert_items", lambda items: 0)

    with caplog.at_level(logging.WARNING, logger="news.service"):
        news_service.refresh(["sz.000777"], days=1)

    assert "supersecret" not in caplog.text
    assert "RuntimeError" in caplog.text
