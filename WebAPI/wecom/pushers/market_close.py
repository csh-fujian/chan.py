# -*- coding: utf-8 -*-
"""
收盘速览渲染器（design §10.2、§10.4）。

分段：指数收盘 → 自选异动 Top5 → 「较昨日新增」（push_signal_snapshot 差分）
→ 日终未完成注记。每段独立 try/except，数据源失败只省略该段；日终注记判定
= 自选任一 code 的最新日线时间戳 < 今日 15:00。文案统一说「较昨日新增」，
不说「今日新出」；末尾附证据充分度声明。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time as dtime
from typing import Any, Optional

from ..push_store import collect_signal_keys, diff_signals
from .market_open import (
    DISCLAIMER,
    _finish,
    _header,
    _render_index_line,
    _render_movers,
)

log = logging.getLogger("wecom.pusher.market_close")


# ---- 数据源包装（测试可直接替换模块属性） ----

def _fetch_index_quotes() -> list[dict[str, Any]]:
    """akshare 实时/收盘指数；失败由调用方省略该段。"""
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


def _kline_last_timestamp(symbol: str, kl_type: str = "K_DAY") -> Optional[int]:
    """该股票最新 K 线时间（毫秒 epoch）。

    优先 ``chan_service.kline_last_timestamp``（后续任务会提供）；本基线没有
    该函数时回退到 DuckDB 最新日线 time_key。取不到返回 None（视为未知，
    不据此判定日终未完成）。
    """
    try:
        from ... import chan_service

        fn = getattr(chan_service, "kline_last_timestamp", None)
        if callable(fn):
            value = fn(symbol, kl_type)
            if value is not None:
                return int(value)
    except Exception as e:
        log.warning("kline_last_timestamp(%s) 失败: %s", symbol, e)

    try:
        import os

        import duckdb

        from ...config import DUCKDB_PATH

        if not os.path.exists(DUCKDB_PATH):
            return None
        conn = duckdb.connect(DUCKDB_PATH, read_only=True)
        try:
            row = conn.execute(
                """SELECT MAX(time_key) FROM kline
                   WHERE code = ? AND kl_type = ? AND autype = 'QFQ'""",
                [symbol, kl_type],
            ).fetchone()
        finally:
            conn.close()
        if not row or row[0] is None:
            return None
        value = row[0]
        if hasattr(value, "timestamp"):
            return int(value.timestamp() * 1000)
        dt = datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
        return int(dt.timestamp() * 1000)
    except Exception as e:
        log.warning("DuckDB 最新 K 线读取失败(%s): %s", symbol, e)
        return None


# ---- 取数 ----

def _collect_watchlist() -> list[dict[str, Any]]:
    """合并所有自选分组的股票（按 code 去重）。"""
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


# ---- 差分与注记 ----

def _fmt_bsp_key(key: Any) -> str:
    parts = str(key).split("|")
    if len(parts) >= 4:
        return "%s %s %s" % (parts[0], parts[1], parts[3])
    return str(key)


def _render_diff() -> Optional[str]:
    """「较昨日新增」段：有新键列出，无基线/无新增给出诚实说明。"""
    keys = collect_signal_keys(days=10)
    diff = diff_signals(keys) or {}
    lines = ["**较昨日新增**"]
    if not diff.get("has_baseline"):
        lines.append("首次运行，无对比基线。")
        return "\n".join(lines)

    new_bsp = diff.get("new_bsp") or []
    flips = diff.get("flipped_patterns") or []
    if not new_bsp and not flips:
        lines.append("较昨日无新增。")
        return "\n".join(lines)

    for key in new_bsp[:10]:
        lines.append("• 买卖点：%s" % _fmt_bsp_key(key))
    for item in flips[:10]:
        if not isinstance(item, dict):
            continue
        lines.append(
            "• 形态翻转：%s %s（%s → %s）"
            % (
                item.get("code") or "",
                item.get("pattern_type") or "",
                item.get("from") or "",
                item.get("to") or "",
            )
        )
    return "\n".join(lines)


def _eod_incomplete(watchlist: list[dict[str, Any]], today: date) -> bool:
    """自选任一 code 的最新日线早于今日 15:00 → 日终计算未完成。"""
    cutoff = int(datetime.combine(today, dtime(15, 0)).timestamp() * 1000)
    for s in watchlist[:10]:
        code = s.get("code")
        if not code:
            continue
        ts = _kline_last_timestamp(code, "K_DAY")
        if ts is not None and ts < cutoff:
            return True
    return False


# ---- 渲染器 ----

def render_market_close(params: dict, today: date) -> tuple[Optional[str], Optional[str]]:
    """收盘速览；返回 (markdown, skip_reason)。"""
    params = params or {}
    segments: list[Optional[str]] = []

    try:
        segments.append(_render_index_line(_fetch_index_quotes()))
    except Exception as e:
        log.warning("收盘速览指数段省略: %s", e)

    watchlist: list[dict[str, Any]] = []
    try:
        watchlist = _collect_watchlist()
        segments.append(_render_movers(watchlist))
    except Exception as e:
        log.warning("收盘速览自选段省略: %s", e)

    try:
        if watchlist and _eod_incomplete(watchlist, today):
            segments.append("**日终计算未完成**，以下为截至上次的数据。")
    except Exception as e:
        log.warning("收盘速览日终注记省略: %s", e)

    try:
        segments.append(_render_diff())
    except Exception as e:
        log.warning("收盘速览差分段省略: %s", e)

    return _finish(_header("收盘速览", params, today), segments)
