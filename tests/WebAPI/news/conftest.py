"""新闻测试套件夹具：隔离可选搜索/RSS 环境变量与进程内搜索节流。"""

from __future__ import annotations

import pytest

from WebAPI.news import news_service

_ENV_NAMES = ("NEWS_SEARCH_URL", "NEWS_SEARCH_KEY", "NEWS_RSS_URLS")


@pytest.fixture(autouse=True)
def _clean_news_env(monkeypatch):
    """默认不配置任何外部新闻源；逐测试清空搜索节流缓存。"""
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    cache = getattr(news_service, "_SEARCH_DONE", None)
    if cache is not None:
        cache.clear()
    monkeypatch.setattr(news_service, "_SEARCH_DONE_DATE", "", raising=False)
    yield
