# -*- coding: utf-8 -*-
"""
推送渲染器共享的数据获取与卡片拼装工具。

``market_open`` / ``market_close`` 共用：指数实时行情、自选股收集、涨跌渲染、
标题与免责声明收尾。数据源函数保持独立 try 的调用方语义——本模块只负责取数，
异常上抛由渲染器的分段 try/except 处理。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable, Optional

# 免责声明统一由 `WebAPI.disclaimer` 提供（值逐字不变），此处重新导出。
from ...disclaimer import DISCLAIMER

log = logging.getLogger("wecom.pusher.common")


def fetch_index_quotes() -> list[dict[str, Any]]:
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


def list_folders() -> list[dict]:
    from ...watchlist_store import list_folders as _list_folders

    return _list_folders()


def get_folder_stocks(folder_id: int) -> list[dict]:
    from ...watchlist_store import get_folder_stocks as _get_folder_stocks

    return _get_folder_stocks(folder_id)


def collect_watchlist(
    list_folders_fn: Optional[Callable[[], list[dict]]] = None,
    get_folder_stocks_fn: Optional[Callable[[int], list[dict]]] = None,
) -> list[dict[str, Any]]:
    """合并所有自选分组的股票（按 code 去重，保留首次出现）。

    可注入取数函数，便于渲染器用模块级别名（测试可替换）而不破坏共享逻辑。
    """
    lf = list_folders_fn or list_folders
    gfs = get_folder_stocks_fn or get_folder_stocks
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for folder in lf() or []:
        fid = folder.get("id")
        if fid is None:
            continue
        try:
            stocks = gfs(fid) or []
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


def render_index_line(quotes: list[dict[str, Any]]) -> Optional[str]:
    if not quotes:
        return None
    return "  ".join("%s %+.2f%%" % (q["name"], q["pct"]) for q in quotes)


def render_movers(stocks: list[dict[str, Any]], top: int = 5) -> Optional[str]:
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


def header(title: str, params: dict, today: date) -> str:
    stamp = today.strftime("%m-%d")
    if params.get("time"):
        stamp = "%s %s" % (stamp, params["time"])
    return "**📊 %s · %s**" % (title, stamp)


def finish(
    header_text: str, segments: list[Optional[str]]
) -> tuple[Optional[str], Optional[str]]:
    parts = [s for s in segments if s]
    if not parts:
        return None, "无指数/自选/关注数据，跳过本次推送"
    return "\n\n".join([header_text] + parts + [DISCLAIMER]), None
