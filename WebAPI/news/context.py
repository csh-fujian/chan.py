"""新闻上下文：代码归一与「近期公告与新闻」提示片段。

- ``normalize_code`` 复用 ``news.providers.eastmoney.normalize_code``（全包唯一
  实现）：裸 6 位代码按首位补 ``sh``/``sz``，支持 ``sz000001``/``sz.000001``/
  ``000001.SZ``；非法输入返回空串。已知限制：北交所裸代码当前按 data 包规则
  推断为 ``sz.``（``market_symbol`` 尚未区分 BJ），不影响沪深。
- ``build_news_context`` 只读新闻存储，任何异常/无 PG/无数据/``limit<=0`` 都
  返回空串，绝不让新闻故障影响问答与归因主流程。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from . import news_store
from .providers.eastmoney import normalize_code

log = logging.getLogger("news.context")

HEADER = "【近期公告与新闻】"
DEFAULT_LIMIT = 5


def format_day(value: Any) -> str:
    """发布时间（毫秒 epoch / datetime / ISO 字符串）→ ``YYYY-MM-DD``。"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value) / 1000.0).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""
    text = str(value or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return ""


def _render(items: list[dict], limit: int) -> str:
    lines: list[str] = []
    for item in items[:limit]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        day = format_day(item.get("published_at"))
        source = str(item.get("source") or "").strip()
        prefix = f"{day} " if day else ""
        suffix = f"（{source}）" if source else ""
        lines.append(f"- {prefix}{title}{suffix}")
    if not lines:
        return ""
    return "\n".join([HEADER, *lines])


def _clamp_limit(value: Any) -> int:
    try:
        batch = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return batch


def build_news_context(code: str, limit: int = DEFAULT_LIMIT) -> str:
    """按代码读取最近 ``limit`` 条新闻并渲染为提示片段；无数据/异常 → ``""``。"""
    normalized = normalize_code(code)
    if not normalized:
        return ""
    batch = _clamp_limit(limit)
    if batch <= 0:
        return ""
    try:
        grouped = news_store.latest_for_codes([normalized], batch)
    except Exception as e:  # noqa: BLE001 - 新闻故障不得影响主流程
        log.warning("读取新闻上下文失败（忽略）: %s: %s", type(e).__name__, e)
        return ""
    items = (grouped.get(normalized) or []) if isinstance(grouped, dict) else []
    return _render(items, batch)


__all__ = [
    "DEFAULT_LIMIT",
    "HEADER",
    "build_news_context",
    "format_day",
    "normalize_code",
]
