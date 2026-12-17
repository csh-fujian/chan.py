# -*- coding: utf-8 -*-
"""
开盘速览渲染器（design §10.2）。

卡片分段：指数涨跌（akshare，失败省略）→ 自选异动 Top5 → 今日关注
（近 3 日未确认且证据分 ≥ min_grade 的买卖点 / 形态预测）。每段独立
try/except：任一数据源失败只省略该段，不阻塞整张卡片；全部为空时返回
``(None, skip_reason)``。文案不含推荐/仓位/胜率承诺，末尾附证据充分度声明。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Optional

from .common import (
    DISCLAIMER,
    collect_watchlist as _collect_watchlist,
    fetch_index_quotes as _fetch_index_quotes,
    finish as _finish,
    get_folder_stocks as _get_folder_stocks,
    header as _header,
    list_folders as _list_folders,
    render_index_line as _render_index_line,
    render_movers as _render_movers,
)

log = logging.getLogger("wecom.pusher.market_open")


def _query_bsp(**kwargs) -> dict:
    from ...bsp_store import query_bsp

    return query_bsp(**kwargs)


def _query_patterns(**kwargs) -> dict:
    """形态查询；若某分支支持 predict 参数则按 predict=pending 取预测中信号。"""
    import inspect

    from ...pattern_store import query_patterns

    params = inspect.signature(query_patterns).parameters
    if "predict" in params and "predict" not in kwargs:
        kwargs["predict"] = "pending"
    return query_patterns(**kwargs)


def _collect_bsp_candidates(today: date, min_grade: int) -> list[dict[str, Any]]:
    """近 3 个日历日、未确认、证据分 ≥ min_grade 的买卖点。"""
    date_from = (today - timedelta(days=3)).isoformat()
    res = _query_bsp(
        date_from=date_from,
        date_to=today.isoformat(),
        is_sure=False,
        page=1,
        page_size=50,
    )
    items = (res or {}).get("items") or []
    picked = []
    for it in items:
        score = it.get("grade_score")
        if score is None or int(score) < min_grade:
            continue
        picked.append(it)
    return picked


def _render_bsp(items: list[dict[str, Any]], top: int = 5) -> Optional[str]:
    if not items:
        return None
    lines = ["**今日关注**"]
    for it in items[:top]:
        bsp_type = str(it.get("bsp_type") or "")
        entry_point = bool(it.get("entry_point"))
        entry_method = it.get("entry_method")
        if entry_point:
            method_cn = "区间套递归" if entry_method == "qjt" else "辅助确认" if entry_method == "aux" else "介入候选"
            type_label = f"{bsp_type}·介" if bsp_type else "介"
            entry_note = f"{method_cn}｜"
        else:
            type_label = bsp_type
            entry_note = "无「介」｜"
        score = it.get("grade_score")
        score_text = f"{score}分" if score is not None else "暂无"
        lines.append(
            "• %s %s %s %s（%s评分 %s · 待确认）"
            % (
                it.get("code") or "",
                it.get("name") or "",
                it.get("kl_type") or "",
                type_label,
                entry_note,
                score_text,
            )
        )
    return "\n".join(lines)


def _has_prediction(item: dict[str, Any]) -> bool:
    if item.get("predict") or item.get("outcome"):
        return True
    detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
    return bool(detail.get("predict") or detail.get("outcome"))


def _collect_pattern_predictions(today: date) -> list[dict[str, Any]]:
    """近 3 日形态预测（本基线无 predict 字段时自然为空）。"""
    date_from = (today - timedelta(days=3)).isoformat()
    res = _query_patterns(
        date_from=date_from,
        date_to=today.isoformat(),
        page=1,
        page_size=20,
    )
    items = (res or {}).get("items") or []
    return [it for it in items if _has_prediction(it)]


def _render_patterns(items: list[dict[str, Any]], top: int = 5) -> Optional[str]:
    if not items:
        return None
    lines = ["**形态预测**"]
    for it in items[:top]:
        lines.append(
            "• %s %s %s（预测中）"
            % (
                it.get("code") or "",
                it.get("kl_type") or "",
                it.get("pattern_type") or "",
            )
        )
    return "\n".join(lines)


def render_market_open(params: dict, today: date) -> tuple[Optional[str], Optional[str]]:
    """开盘速览；返回 (markdown, skip_reason)。"""
    params = params or {}
    segments: list[Optional[str]] = []

    try:
        segments.append(_render_index_line(_fetch_index_quotes()))
    except Exception as e:
        log.warning("开盘速览指数段省略: %s", e)

    try:
        watchlist = _collect_watchlist(_list_folders, _get_folder_stocks)
        segments.append(_render_movers(watchlist))
    except Exception as e:
        log.warning("开盘速览自选段省略: %s", e)

    try:
        min_grade = int(params.get("min_grade", 70) or 70)
    except (TypeError, ValueError):
        min_grade = 70
    try:
        segments.append(_render_bsp(_collect_bsp_candidates(today, min_grade)))
    except Exception as e:
        log.warning("开盘速览买卖点段省略: %s", e)

    try:
        segments.append(_render_patterns(_collect_pattern_predictions(today)))
    except Exception as e:
        log.warning("开盘速览形态段省略: %s", e)

    return _finish(_header("开盘速览", params, today), segments)
