# ruff: noqa: BLE001
"""新闻采集服务：公告 + 可选搜索 + 可选 RSS，合并入库。

- 东财公告按最近 ``days`` 个自然日逐日抓取；单日失败只记``failed_dates``。
- 联网搜索仅对显式请求代码集的前 ``SEARCH_MAX_CODES`` 个代码执行（每日每代码
  至多一次），查询 ``"{code} 公告"``；未配置/异常返回空，不影响其它来源。
- RSS feed 来自 ``NEWS_RSS_URLS``（全局来源，``code=""``）；坏源逐个跳过。
- 三类来源失败互相隔离；返回值保持 ``{fetched, inserted, failed_dates}``。
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta

from . import news_store
from .context import normalize_code
from .providers import eastmoney, rss, search

log = logging.getLogger("news.service")

# 联网搜索的代码上限（开发样本；避免对每个代码都发起收费/限流搜索）。
SEARCH_MAX_CODES = 10
SEARCH_LIMIT = 10
RSS_LIMIT = 20


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    return value if value > 0 else int(default)


NEWS_LOOKBACK_DAYS = _env_int("NEWS_LOOKBACK_DAYS", 3)


def _upsert(items: list[dict]) -> int:
    """补 ``content_hash`` 后写入；空列表不触库，返回实际插入条数。"""
    stamped: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        item["content_hash"] = news_store.content_hash(
            item.get("source") or "",
            item.get("code") or "",
            item.get("title") or "",
            item.get("url") or "",
        )
        stamped.append(item)
    if not stamped:
        return 0
    return int(news_store.upsert_items(stamped) or 0)


def _search_codes(codes: list[str] | None) -> list[str]:
    """归一、保序去重并截断到搜索上限；``None``/空集合返回空列表。"""
    if not codes:
        return []
    unique: list[str] = []
    for raw in codes:
        code = normalize_code(raw)
        if code and code not in unique:
            unique.append(code)
    return unique[:SEARCH_MAX_CODES]


def _refresh_search(codes: list[str] | None) -> tuple[int, int]:
    """按代码抓取搜索新闻；单个代码失败不影响其它代码。"""
    fetched = inserted = 0
    for code in _search_codes(codes):
        try:
            items = search.fetch(f"{code} 公告", SEARCH_LIMIT)
            for item in items:
                item["code"] = code
                item.setdefault("source", "search")
            inserted += _upsert(items)
            fetched += len(items)
        except Exception as e:
            log.warning(
                "搜索新闻失败（跳过）%s: %s: %s", code, type(e).__name__, e
            )
    return fetched, inserted


def _refresh_rss() -> tuple[int, int]:
    """抓取全部 RSS feed；全局新闻的代码为空串，单个源失败跳过。"""
    fetched = inserted = 0
    for url in rss.feeds():
        try:
            items = rss.fetch(url, RSS_LIMIT)
            for item in items:
                item["code"] = ""
                item.setdefault("source", "rss")
                item.setdefault("market", "cn")
            inserted += _upsert(items)
            fetched += len(items)
        except Exception as e:
            log.warning("RSS 新闻失败（跳过）%s: %s: %s", url, type(e).__name__, e)
    return fetched, inserted


def refresh(
    codes: list[str] | None = None, days: int = NEWS_LOOKBACK_DAYS
) -> dict:
    """抓取公告/搜索/RSS 并写入 ``news_item``。

    - ``codes is None``：公告抓取全市场；跳过按代码搜索，RSS 仍执行；
    - ``codes == []``：明确的空集合，直接返回零值（不触网）；
    - 返回 ``{fetched, inserted, failed_dates}``，失败日期按 ``YYYY-MM-DD``。
    """
    if codes == []:
        return {"fetched": 0, "inserted": 0, "failed_dates": []}

    try:
        span = max(1, int(days))
    except (TypeError, ValueError):
        span = NEWS_LOOKBACK_DAYS

    today = date.today()
    fetched = 0
    inserted = 0
    failed_dates: list[str] = []

    for offset in range(span):
        day = (today - timedelta(days=offset)).isoformat()
        try:
            items = eastmoney.fetch_announcements(day, codes)
            written = _upsert(items)
            fetched += len(items)
            inserted += int(written or 0)
        except Exception as e:
            failed_dates.append(day)
            log.warning(
                "新闻采集失败 %s: %s: %s", day, type(e).__name__, e
            )
            continue

    search_fetched, search_inserted = _refresh_search(codes)
    rss_fetched, rss_inserted = _refresh_rss()
    fetched += search_fetched + rss_fetched
    inserted += search_inserted + rss_inserted

    if failed_dates:
        log.warning("新闻采集完成，失败日期: %s", ", ".join(failed_dates))
    return {"fetched": fetched, "inserted": inserted, "failed_dates": failed_dates}


__all__ = [
    "NEWS_LOOKBACK_DAYS",
    "RSS_LIMIT",
    "SEARCH_LIMIT",
    "SEARCH_MAX_CODES",
    "refresh",
]
