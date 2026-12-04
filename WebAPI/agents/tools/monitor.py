# -*- coding: utf-8 -*-
"""监控与自选工具 — 列表查询与加/删自选（写操作需交易员权限）。"""

import logging

from ... import monitor_store, watchlist_store

log = logging.getLogger("agents.tools.monitor")

_ERROR_TEXT = "数据暂时取不到，请稍后再试。"
_PERMISSION_TEXT = "这个操作需要交易员权限，请联系管理员。"
_DEFAULT_FOLDER_NAME = "默认自选"
_SHOW_LIMIT = 50

# 角色高低（trader 及以上才允许写自选）
_ROLE_RANK = {"viewer": 0, "trader": 1, "admin": 2}


def _has_trader(user_role: str) -> bool:
    """是否满足交易员权限（trader/admin）。"""
    return _ROLE_RANK.get((user_role or "").strip().lower(), 0) >= _ROLE_RANK["trader"]


def _normalize_code(code: str) -> str:
    """6 位纯数字代码补市场前缀（6→sh，其余→sz）；其他形态原样返回。"""
    text = (code or "").strip()
    if len(text) == 6 and text.isdigit():
        return ("sh." if text.startswith("6") else "sz.") + text
    return text


def list_watchlist() -> str:
    """列出全部自选分组与股票（系统共享）。"""
    try:
        folders = watchlist_store.list_folders() or []
        if not folders:
            return "系统共享的自选列表为空。"
        lines = ["系统共享的自选："]
        for folder in folders:
            stocks = watchlist_store.get_folder_stocks(folder.get("id")) or []
            lines.append(f"【{folder.get('name', '')}】共 {len(stocks)} 只")
            for stock in stocks[:_SHOW_LIMIT]:
                lines.append(f"- {stock.get('code', '')} {stock.get('name', '')}")
        return "\n".join(lines)
    except Exception:
        log.exception("list_watchlist 失败")
        return _ERROR_TEXT


def list_monitoring(keyword: str = "") -> str:
    """列出当前监控中的股票（系统共享），可按关键词过滤。"""
    try:
        rows = monitor_store.list_monitoring(keyword or "") or []
        if not rows:
            return "当前没有处于监控中的股票。" if not keyword else f"没有匹配「{keyword}」的监控记录。"
        lines = ["系统共享的监控列表："]
        for row in rows[:_SHOW_LIMIT]:
            name = row.get("name") or row.get("stock_name") or ""
            pnl = row.get("pnl_pct")
            try:
                pnl_text = f"{float(pnl):+.2f}%" if pnl is not None else "--"
            except (TypeError, ValueError):
                pnl_text = "--"
            lines.append(
                f"- {row.get('code', '')} {name} "
                f"（{row.get('kl_type', '')}）起始价={row.get('entry_price', '--')} 盈亏={pnl_text}"
            )
        return "\n".join(lines)
    except Exception:
        log.exception("list_monitoring 失败: keyword=%r", keyword)
        return _ERROR_TEXT


def add_watchlist(code: str, user_role: str) -> str:
    """加入自选默认分组（trader+）。`user_role` 由 runner 注入，不暴露给 LLM。"""
    try:
        if not _has_trader(user_role):
            return _PERMISSION_TEXT
        normalized = _normalize_code(code)
        if not normalized:
            return "请提供要加入自选的股票代码。"
        folders = watchlist_store.list_folders() or []
        folder = folders[0] if folders else watchlist_store.create_folder(_DEFAULT_FOLDER_NAME)
        folder_name = folder.get("name") or _DEFAULT_FOLDER_NAME
        added = watchlist_store.add_stock(folder.get("id"), normalized)
        if added:
            return f"已加入自选「{folder_name}」：{normalized}"
        return f"{normalized} 已在自选「{folder_name}」中。"
    except Exception:
        log.exception("add_watchlist 失败: code=%r", code)
        return _ERROR_TEXT


def remove_watchlist(code: str, user_role: str) -> str:
    """从自选默认分组移出（trader+）。`user_role` 由 runner 注入，不暴露给 LLM。"""
    try:
        if not _has_trader(user_role):
            return _PERMISSION_TEXT
        normalized = _normalize_code(code)
        if not normalized:
            return "请提供要移出自选的股票代码。"
        folders = watchlist_store.list_folders() or []
        if not folders:
            return "系统共享的自选列表为空，没有可移出的股票。"
        folder = folders[0]
        folder_name = folder.get("name") or _DEFAULT_FOLDER_NAME
        removed = watchlist_store.remove_stock(folder.get("id"), normalized)
        if removed:
            return f"已从自选「{folder_name}」移出：{normalized}"
        return f"自选「{folder_name}」里没有 {normalized}。"
    except Exception:
        log.exception("remove_watchlist 失败: code=%r", code)
        return _ERROR_TEXT
