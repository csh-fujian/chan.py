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

# 进程内搜索节流：同一天同一代码最多搜索一次（内存态，跨日自动清空）。
_SEARCH_DONE: set[tuple[str, str]] = set()
_SEARCH_DONE_DATE = ""


def _reset_search_done(day_key: str) -> None:
    global _SEARCH_DONE_DATE
    if day_key != _SEARCH_DONE_DATE:
        _SEARCH_DONE.clear()
        _SEARCH_DONE_DATE = day_key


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
    """补 ``content_hash`` 后写入；空列表不触库，返回实际插入条数。

    写入失败（PG 不可达/写失败）统一转 ``StoreUnavailable``：公告按日循环
    捕获后记入 ``failed_dates``，搜索/RSS 由各自来源的 try/except 隔离。
    """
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
    written = int(news_store.upsert_items(stamped) or 0)
    if written < 0:
        raise news_store.StoreUnavailable("写入新闻失败")
    return written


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


def _refresh_search(codes: list[str] | None, today: date) -> tuple[int, int]:
    """按代码抓取搜索新闻；同一天同一代码至多一次，单代码失败不影响其它代码。"""
    day_key = today.isoformat()
    _reset_search_done(day_key)
    fetched = inserted = 0
    for code in _search_codes(codes):
        key = (day_key, code)
        if key in _SEARCH_DONE:
            continue
        _SEARCH_DONE.add(key)  # 先占位：失败也不在同一日反复重试
        try:
            items = search.fetch(f"{code} 公告", SEARCH_LIMIT)
            for item in items:
                item["code"] = code
                item.setdefault("source", "search")
            inserted += _upsert(items)
            fetched += len(items)
        except Exception as e:
            # 只记异常类型：搜索请求可能携带 URL/token，异常文本不得入日志。
            log.warning("搜索新闻失败（跳过）%s: %s", code, type(e).__name__)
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
            # 只记录 host：feed URL/异常文本可能携带 token，禁止入日志。
            log.warning(
                "RSS 新闻失败（跳过）%s: %s", rss.feed_host(url) or "rss", type(e).__name__
            )
    return fetched, inserted


def refresh(
    codes: list[str] | None = None, days: int = NEWS_LOOKBACK_DAYS
) -> dict:
    """抓取公告/搜索/RSS 并写入 ``news_item``。

    - ``codes is None``：公告抓取全市场；跳过按代码搜索；RSS 仍执行；
    - ``codes == []``：跳过公告与搜索（不触网），**仍执行全局 RSS**；
    - 单日抓取或**写入**失败只记 ``failed_dates``，不向调用方抛出；
    - 返回 ``{fetched, inserted, failed_dates}``，失败日期按 ``YYYY-MM-DD``。
    """
    try:
        span = max(1, int(days))
    except (TypeError, ValueError):
        span = NEWS_LOOKBACK_DAYS

    today = date.today()
    fetched = 0
    inserted = 0
    failed_dates: list[str] = []

    if codes != []:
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
        search_fetched, search_inserted = _refresh_search(codes, today)
    else:
        # 空代码集：公告与搜索均跳过，但全局 RSS 仍需采集。
        search_fetched = search_inserted = 0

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
