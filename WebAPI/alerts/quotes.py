# ruff: noqa: BLE001
"""A 股实时行情适配（Phase 2：委托 ``DataSourceManager``）。

``fetch_quotes`` 保留 Phase 1 的签名与原格式代码键；内部改为
``data.get_manager().get_quotes(codes)``，由管理器的多源回退、30 秒缓存与
熔断决定实际数据源。任何异常记一条日志并返回 ``{}``，让调用方按「本轮无
行情」跳过，不影响预警循环。
"""

from __future__ import annotations

import logging

from ..data import get_manager

log = logging.getLogger("alerts.quotes")


def normalize(code: str) -> str:
    """``sz.000001`` → ``000001``；无前缀原样返回（去空白、小写）。"""
    text = (code or "").strip().lower()
    if "." in text:
        return text.split(".", 1)[1]
    return text


def fetch_quotes(codes: list[str]) -> dict[str, dict]:
    """按原格式代码返回实时快照；键为传入代码，失败返回 ``{}``。"""
    wanted = [c for c in (codes or []) if c]
    if not wanted:
        return {}

    try:
        return get_manager().get_quotes(wanted)
    except Exception as e:
        log.warning("拉取 A 股实时行情失败（本轮按空处理）: %s", e)
        return {}
