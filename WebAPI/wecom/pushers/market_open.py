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

log = logging.getLogger("wecom.pusher.market_open")

DISCLAIMER = "证据充分度，不构成投资建议"


# ---- 数据源包装（测试可直接替换模块属性） ----

def _fetch_index_quotes() -> list[dict[str, Any]]:
    """akshare 实时指数（上证/深证/创业板）；任何失败由调用方省略该段。"""
    import akshare as ak

    df = ak.stock_zh_index_spot_em(symbol="沪深重要指数")
    wanted = {
        "上证指数": "上证",
        "深证成指": "深证",
        "创业板指": "创业板",
        "000001": "上证",
        "399001": "深证",
        "399006": "创业板",
    }
    order = ["上证", "深证", "创业板"]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rec in df.to_dict("records"):
        key_name = str(rec.get("名称") or "")
        key_code = str(rec.get("代码") or "")
        label = wanted.get(key_name) or wanted.get(key_code)
        if not label or label in seen:
            continue
        try:
            pct = float(rec.get("涨跌幅"))
        except (TypeError, ValueError):
            continue
        out.append({"name": label, "pct": pct})
        seen.add(label)
    out.sort(key=lambda x: order.index(x["name"]) if x["name"] in order else 99)
    return out


def _list_folders() -> list[dict]:
    from ...watchlist_store import list_folders

    return list_folders()


def _get_folder_stocks(folder_id: int) -> list[dict]:
    from ...watchlist_store import get_folder_stocks

    return get_folder_stocks(folder_id)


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


# ---- 取数与格式化 ----

def _collect_watchlist() -> list[dict[str, Any]]:
    """合并所有自选分组的股票（按 code 去重，保留首次出现）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for folder in _list_folders() or []:
        fid = folder.get("id")
        if fid is None:
            continue
        try:
            stocks = _get_folder_stocks(fid) or []
        except Exception as e:
            log.warning("自选分组 %s 行情失败: %s", fid, e)
            continue
        for s in stocks:
            code = s.get("code")
            if not code or code in seen:
                continue
            seen.add(code)
            out.append(s)
    return out


def _render_index_line(quotes: list[dict[str, Any]]) -> Optional[str]:
    if not quotes:
        return None
    return "  ".join("%s %+.2f%%" % (q["name"], q["pct"]) for q in quotes)


def _render_movers(stocks: list[dict[str, Any]], top: int = 5) -> Optional[str]:
    ranked = [
        s
        for s in stocks
        if isinstance(s.get("change_pct"), (int, float))
        and s.get("code")
    ]
    if not ranked:
        return None
    ranked.sort(key=lambda s: abs(float(s["change_pct"])), reverse=True)
    lines = ["**自选异动**"]
    for s in ranked[:top]:
        lines.append(
            "• %s(%s) %+.2f%%"
            % (s.get("name") or s["code"], s["code"], float(s["change_pct"]))
        )
    return "\n".join(lines)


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
        lines.append(
            "• %s %s %s %s（证据 %s · 待确认）"
            % (
                it.get("code") or "",
                it.get("name") or "",
                it.get("kl_type") or "",
                it.get("bsp_type") or "",
                it.get("grade_score"),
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


def _header(title: str, params: dict, today: date) -> str:
    stamp = today.strftime("%m-%d")
    if params.get("time"):
        stamp = "%s %s" % (stamp, params["time"])
    return "**📊 %s · %s**" % (title, stamp)


def _finish(
    header: str, segments: list[Optional[str]]
) -> tuple[Optional[str], Optional[str]]:
    parts = [s for s in segments if s]
    if not parts:
        return None, "无指数/自选/关注数据，跳过本次推送"
    return "\n\n".join([header] + parts + [DISCLAIMER]), None


# ---- 渲染器 ----

def render_market_open(params: dict, today: date) -> tuple[Optional[str], Optional[str]]:
    """开盘速览；返回 (markdown, skip_reason)。"""
    params = params or {}
    segments: list[Optional[str]] = []

    try:
        segments.append(_render_index_line(_fetch_index_quotes()))
    except Exception as e:
        log.warning("开盘速览指数段省略: %s", e)

    watchlist: list[dict[str, Any]] = []
    try:
        watchlist = _collect_watchlist()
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
