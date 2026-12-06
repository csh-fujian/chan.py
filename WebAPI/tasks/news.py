"""新闻采集任务：每日抓取自选 ∪ 监控 ∪ 近 7 日信号代码的公告。

``news_loop`` 与 ``eod_loop`` 同形：等到 ``NEWS_FETCH_AT``（默认 18:10）后
在 ``asyncio.to_thread`` 中跑 ``task_manager.record("news_fetch", ...)``；
单轮异常只记日志、循环继续，关停时由 lifespan 取消。
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, timedelta

from .. import monitor_store, watchlist_store
from ..news import news_service
from ..news.providers.eastmoney import normalize_code
from ..signals import signal_store
from . import task_manager
from .eod import _seconds_until

log = logging.getLogger("news.task")


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "off", "no")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    return value if value > 0 else int(default)


NEWS_ENABLED = _env_flag("NEWS_ENABLED", True)
NEWS_FETCH_AT = os.environ.get("NEWS_FETCH_AT", "18:10")
NEWS_LOOKBACK_DAYS = _env_int("NEWS_LOOKBACK_DAYS", 3)

# 信号代码回看窗口（自然日）
SIGNAL_LOOKBACK_DAYS = 7
_SIGNAL_PAGE_SIZE = 500
_SIGNAL_MAX_PAGES = 20


def _collect_codes() -> list[str]:
    """自选 ∪ 监控 ∪ 近 7 日信号代码，归一后去重排序；单源失败不影响其它源。"""
    collected: list[str] = []

    def add(raw) -> None:
        code = normalize_code(raw)
        if code:
            collected.append(code)

    try:
        for folder in watchlist_store.list_folders() or []:
            for code in folder.get("codes") or []:
                add(code)
    except Exception as e:
        log.warning("读取自选代码失败（继续）: %s: %s", type(e).__name__, e)

    try:
        for row in monitor_store.list_monitoring() or []:
            add(row.get("code"))
    except Exception as e:
        log.warning("读取监控代码失败（继续）: %s: %s", type(e).__name__, e)

    try:
        date_from = (
            date.today() - timedelta(days=SIGNAL_LOOKBACK_DAYS)
        ).isoformat()
        page = 1
        while page <= _SIGNAL_MAX_PAGES:
            data = signal_store.list_events(
                kind="",
                date_from=date_from,
                page=page,
                page_size=_SIGNAL_PAGE_SIZE,
            ) or {}
            items = data.get("items") or []
            for event in items:
                add(event.get("code"))
            total = int(data.get("total") or 0)
            if not items or page * _SIGNAL_PAGE_SIZE >= total:
                break
            page += 1
    except Exception as e:
        log.warning("读取信号代码失败（继续）: %s: %s", type(e).__name__, e)

    return sorted(set(collected))


def run_news_fetch(run_id) -> dict:
    """任务入口：收集股票池并按 ``NEWS_LOOKBACK_DAYS`` 抓取公告。"""
    codes = _collect_codes()
    result = news_service.refresh(codes, NEWS_LOOKBACK_DAYS)
    log.info(
        "新闻采集: codes=%d fetched=%d inserted=%d failed_dates=%s",
        len(codes),
        result.get("fetched", 0),
        result.get("inserted", 0),
        result.get("failed_dates") or [],
    )
    return result


async def news_loop() -> None:
    """每日定时采集；``NEWS_ENABLED=0/false/off/no`` 时不启动。"""
    if not NEWS_ENABLED:
        log.info("新闻采集未启用 (NEWS_ENABLED=0)")
        return
    while True:
        await asyncio.sleep(_seconds_until(NEWS_FETCH_AT))
        try:
            await asyncio.to_thread(
                task_manager.record, "news_fetch", run_news_fetch
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("新闻采集任务失败（下一轮继续）")


__all__ = [
    "NEWS_ENABLED",
    "NEWS_FETCH_AT",
    "NEWS_LOOKBACK_DAYS",
    "_collect_codes",
    "news_loop",
    "run_news_fetch",
]
