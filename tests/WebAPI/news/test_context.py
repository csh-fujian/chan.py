"""新闻上下文与代码归一契约（不依赖 PG）。"""

from __future__ import annotations

from datetime import datetime

import pytest

from WebAPI.news import context


def _ms(day: int, hour: int = 12) -> int:
    return int(datetime(2026, 12, day, hour).timestamp() * 1000)


def test_normalize_code_variants():
    assert context.normalize_code("000001") == "sz.000001"
    assert context.normalize_code("600000") == "sh.600000"
    assert context.normalize_code("000001.SZ") == "sz.000001"
    assert context.normalize_code("sh.600000") == "sh.600000"
    assert context.normalize_code("sz000001") == "sz.000001"
    assert context.normalize_code("") == ""


def test_normalize_code_documents_bj_as_sz():
    # 已知限制：北交所代码当前按 data 包规则推断为 sz.（不影响沪深）。
    assert context.normalize_code("430047") == "sz.430047"


def test_build_news_context_renders_header_and_lines(monkeypatch):
    seen: dict = {}

    def fake_latest(codes, limit=5):
        seen.update({"codes": codes, "limit": limit})
        return {
            "sz.000001": [
                {
                    "title": "2026年年度报告",
                    "source": "eastmoney",
                    "published_at": _ms(5),
                },
                {
                    "title": "关于回购的公告",
                    "source": "eastmoney",
                    "published_at": _ms(4),
                },
            ]
        }

    monkeypatch.setattr(context.news_store, "latest_for_codes", fake_latest)

    text = context.build_news_context("000001", limit=2)

    assert seen == {"codes": ["sz.000001"], "limit": 2}
    assert text == (
        "【近期公告与新闻】\n"
        "- 2026-12-05 2026年年度报告（eastmoney）\n"
        "- 2026-12-04 关于回购的公告（eastmoney）"
    )


def test_build_news_context_empty_returns_empty_string(monkeypatch):
    monkeypatch.setattr(
        context.news_store,
        "latest_for_codes",
        lambda codes, limit=5: {code: [] for code in codes},
    )

    assert context.build_news_context("sz.000001") == ""


def test_build_news_context_skips_blank_titles(monkeypatch):
    monkeypatch.setattr(
        context.news_store,
        "latest_for_codes",
        lambda codes, limit=5: {"sz.000001": [{"title": "  ", "source": "x"}]},
    )

    assert context.build_news_context("sz.000001") == ""


def test_build_news_context_invalid_code_returns_empty(monkeypatch):
    def fail(*args, **kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("非法代码不应读取存储")

    monkeypatch.setattr(context.news_store, "latest_for_codes", fail)

    assert context.build_news_context("") == ""


def test_build_news_context_store_failure_returns_empty(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("pg down")

    monkeypatch.setattr(context.news_store, "latest_for_codes", boom)

    assert context.build_news_context("sz.000001") == ""


def test_build_news_context_zero_limit_returns_empty_without_store(monkeypatch):
    monkeypatch.setattr(
        context.news_store,
        "latest_for_codes",
        lambda *args, **kwargs: pytest.fail("limit=0 不应读取存储"),
    )

    assert context.build_news_context("sz.000001", limit=0) == ""
    assert context.build_news_context("sz.000001", limit=-3) == ""
