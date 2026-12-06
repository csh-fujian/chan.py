# ruff: noqa: BLE001
"""可选 RSS 新闻源。

``NEWS_RSS_URLS`` 为逗号分隔的 feed 地址；逐个用 ``requests.get(timeout=5)``
抓取并用标准库 ``xml.etree.ElementTree`` 解析 ``item``。坏源（网络/HTTP/XML/
结构异常）直接跳过，不影响其它 feed；不引入额外依赖。
"""

from __future__ import annotations

import logging
import os
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree

import requests

log = logging.getLogger("news.rss")

TIMEOUT_SECONDS = 5
DEFAULT_LIMIT = 20


def feeds() -> list[str]:
    """读取 ``NEWS_RSS_URLS``（逗号分隔，去空去空白）；未配置返回空列表。"""
    raw = os.environ.get("NEWS_RSS_URLS", "")
    return [url.strip() for url in raw.split(",") if url.strip()]


def feed_host(url: str) -> str:
    """feed 地址的 hostname（不含端口/路径/查询串）；失败返回空串。"""
    try:
        return urlsplit(str(url or "")).hostname or ""
    except ValueError:
        return ""


def _local(tag) -> str:
    text = str(tag or "")
    return text.rsplit("}", 1)[-1].lower()


def _child_text(node, name: str) -> str:
    for child in node:
        if _local(child.tag) == name:
            return "".join(child.itertext()).strip()
    return ""


def _published(text: str):
    """RFC 822 ``pubDate`` → datetime；无效/未知格式返回 ``None``。"""
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None


def _limit(value, default: int = DEFAULT_LIMIT) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(1, min(number, 100))


def fetch(url: str, limit: int = DEFAULT_LIMIT) -> list[dict]:
    """抓取并解析单个 RSS feed；任何失败返回 ``[]``。"""
    address = str(url or "").strip()
    if not address:
        return []
    try:
        resp = requests.get(address, timeout=TIMEOUT_SECONDS)
        resp.raise_for_status()
        payload = getattr(resp, "content", None)
        if payload is None:
            payload = getattr(resp, "text", "") or ""
        root = ElementTree.fromstring(payload)
    except Exception as e:  # noqa: BLE001 - 坏源跳过
        # 只记录 host：feed URL/异常文本可能携带 token，禁止入日志。
        log.warning(
            "RSS 抓取失败（跳过）%s: %s", feed_host(address) or "rss", type(e).__name__
        )
        return []

    source = feed_host(address) or "rss"
    batch = _limit(limit)
    items: list[dict] = []
    for node in root.iter():
        if _local(node.tag) != "item":
            continue
        title = _child_text(node, "title")
        if not title:
            continue
        items.append(
            {
                "source": source,
                "title": title,
                "url": _child_text(node, "link"),
                "summary": _child_text(node, "description"),
                "published_at": _published(_child_text(node, "pubdate")),
            }
        )
        if len(items) >= batch:
            break
    return items


__all__ = ["DEFAULT_LIMIT", "TIMEOUT_SECONDS", "feed_host", "feeds", "fetch"]
