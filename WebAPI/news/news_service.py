# ruff: noqa: BLE001
"""新闻采集服务：按天抓取东财公告并入库。

``refresh`` 遍历最近 ``days`` 个自然日（含今天），每天独立 try/except：
单日失败只记入 ``failed_dates``，其它日期继续。空库/空结果不抛异常。
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta

from . import news_store
from .providers import eastmoney

log = logging.getLogger("news.service")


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


def refresh(
    codes: list[str] | None = None, days: int = NEWS_LOOKBACK_DAYS
) -> dict:
    """抓取最近 ``days`` 天公告并写入 ``news_item``。

    - ``codes is None``：抓取全市场公告；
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
            for item in items:
                item["content_hash"] = news_store.content_hash(
                    item.get("source") or "",
                    item.get("code") or "",
                    item.get("title") or "",
                    item.get("url") or "",
                )
            written = news_store.upsert_items(items)
            fetched += len(items)
            inserted += int(written or 0)
        except Exception as e:
            failed_dates.append(day)
            log.warning(
                "新闻采集失败 %s: %s: %s", day, type(e).__name__, e
            )
            continue

    if failed_dates:
        log.warning("新闻采集完成，失败日期: %s", ", ".join(failed_dates))
    return {"fetched": fetched, "inserted": inserted, "failed_dates": failed_dates}


__all__ = ["NEWS_LOOKBACK_DAYS", "refresh"]
