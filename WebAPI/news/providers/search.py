# ruff: noqa: BLE001
"""可选联网搜索新闻源。

只有同时配置 ``NEWS_SEARCH_URL`` 与 ``NEWS_SEARCH_KEY`` 才启用；未配置时直接
返回空列表（零网络请求）。请求体 ``{query, count}``，Bearer 鉴权，响应兼容
``{"results": [...]}`` 与 ``{"web": {"results": [...]}}``。任何异常（未配置、
网络、HTTP、JSON、结构不符）统一返回 ``[]``，由调用方按来源隔离。
"""

from __future__ import annotations

import logging
import os

import requests

log = logging.getLogger("news.search")

TIMEOUT_SECONDS = 5
DEFAULT_LIMIT = 10


def _limit(value, default: int = DEFAULT_LIMIT) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(1, min(number, 50))


def _results(payload) -> list[dict]:
    """兼容 ``results`` 与 ``web.results`` 两种响应结构。"""
    if not isinstance(payload, dict):
        return []
    results = payload.get("results")
    if not isinstance(results, list):
        web = payload.get("web")
        results = web.get("results") if isinstance(web, dict) else None
    if not isinstance(results, list):
        return []
    return [item for item in results if isinstance(item, dict)]


def fetch(query: str, limit: int = DEFAULT_LIMIT) -> list[dict]:
    """搜索新闻；未配置或任何失败返回 ``[]``。"""
    url = os.environ.get("NEWS_SEARCH_URL", "").strip()
    key = os.environ.get("NEWS_SEARCH_KEY", "").strip()
    if not url or not key:
        return []
    text = str(query or "").strip()
    if not text:
        return []

    count = _limit(limit)
    try:
        resp = requests.post(
            url,
            json={"query": text, "count": count},
            headers={"Authorization": f"Bearer {key}"},
            timeout=TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as e:  # noqa: BLE001 - 可选源失败不得影响采集
        # 只记异常类型：请求 URL/响应文本可能携带 token，禁止入日志。
        log.warning("搜索新闻失败（忽略）: %s", type(e).__name__)
        return []

    items: list[dict] = []
    for result in _results(payload):
        title = str(result.get("title") or "").strip()
        if not title:
            continue
        items.append(
            {
                "source": "search",
                "title": title,
                "url": str(result.get("url") or "").strip(),
                "summary": str(result.get("snippet") or "").strip(),
                "published_at": result.get("published_at"),
                "raw": dict(result),
            }
        )
        if len(items) >= count:
            break
    return items


__all__ = ["DEFAULT_LIMIT", "TIMEOUT_SECONDS", "fetch"]
