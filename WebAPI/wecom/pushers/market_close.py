# -*- coding: utf-8 -*-
"""
收盘速览渲染器（design §10.2、§10.4）。

分段：指数收盘 → 自选异动 Top5 → 「较昨日新增」（push_signal_snapshot 差分）
→ 日终注记。每段独立 try/except，数据源失败只省略该段；差分段不可用时注明
「较昨日新增暂不可用」但仍发送其余内容。日终注记判定 = 自选抽样个股最新
**日线日期**的**最大值**早于 today（市场级水位，与调度器同口径；一只停牌股
不会每天加注记）；内存完成标记不是今天时另加「状态未知」注记。日线 time_key
恒为 00:00，不能拿 15:00 当阈值。文案统一说「较昨日新增」，不说「今日新出」；
末尾附证据充分度声明。
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Optional

from ChanAnalyse.Common.CEnum import KL_TYPE, autype_for

from ..push_store import collect_signal_keys, diff_signals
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

log = logging.getLogger("wecom.pusher.market_close")


def _kline_last_timestamp(symbol: str, kl_type: str = "K_DAY") -> Optional[int]:
    """该股票最新 K 线时间（毫秒 epoch）。

    优先 ``chan_service.kline_last_timestamp``（后续任务会提供）；本基线没有
    该函数时回退到 DuckDB 最新日线 time_key。取不到返回 None（视为未知，
    不据此判定日终未完成）。日线的 time_key 是 ``YYYY-MM-DD 00:00:00``，
    调用方必须按日期比较，不能与 15:00 比较。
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
                   WHERE code = ? AND kl_type = ? AND autype = ?""",
                [symbol, kl_type, autype_for(KL_TYPE[kl_type]).name],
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


def _eod_incomplete(watchlist: list[dict[str, Any]], today: date) -> bool:
    """市场级日终水位（抽样个股最新日线日期的最大值）早于 today。

    与调度器 ``_latest_kline_date`` 口径一致：任一抽样个股今日已有日线即视为
    当日行情已入库。只按「全部滞后」判定，避免一只停牌股每天都加注记。
    日线 time_key 的小时/分钟恒为 0，因此按日期比较。
    """
    dates: list[date] = []
    for s in watchlist[:10]:
        code = s.get("code")
        if not code:
            continue
        ts = _kline_last_timestamp(code, "K_DAY")
        if ts is None:
            continue
        dates.append(datetime.fromtimestamp(ts / 1000).date())
    if not dates:
        return False
    return max(dates) < today


def _eod_marker_is_today(today: date) -> bool:
    """日终流水线的内存完成标记是否为今天；读取失败按「未知」处理。"""
    try:
        from ... import incremental_engine

        ok_at = incremental_engine.get_last_eod_ok_at()
    except Exception as e:
        log.warning("读取日终完成标记失败（按未知处理）: %s", e)
        return False
    return ok_at is not None and ok_at.date() == today


def _fmt_bsp_key(key: Any) -> str:
    parts = str(key).split("|")
    if len(parts) >= 4:
        return "%s %s %s" % (parts[0], parts[1], parts[3])
    return str(key)


def _render_diff(today: date) -> Optional[str]:
    """「较昨日新增」段；数据源不可用时返回 None（由调用方注明暂不可用）。

    采集失败的数据源既不参与差分也不写当日快照（避免空基线污染次日）；
    只剩部分类时在段内注明缺失项；两类都失败 → 省略整段，但不阻断整张卡片。
    """
    keys, failed = collect_signal_keys(days=10, today=today, with_status=True)
    selected = {"bsp", "pattern"} - set(failed)
    if not selected:
        return None

    diff = diff_signals(
        {k: keys.get(k, set()) for k in selected},
        today_date=today,
        kinds=selected,
    ) or {}

    lines = ["**较昨日新增**"]
    if "bsp" in failed:
        lines.append("（买卖点数据源暂不可用，本次未纳入对比）")
    if "pattern" in failed:
        lines.append("（形态数据源暂不可用，本次未纳入对比）")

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
        watchlist = _collect_watchlist(_list_folders, _get_folder_stocks)
        segments.append(_render_movers(watchlist))
    except Exception as e:
        log.warning("收盘速览自选段省略: %s", e)

    try:
        if watchlist and _eod_incomplete(watchlist, today):
            segments.append("**日终计算未完成**，以下为截至上次的数据。")
    except Exception as e:
        log.warning("收盘速览日终注记省略: %s", e)

    # 内存完成标记不是今天（重启/引擎未跑）→ 单独注明状态未知，
    # 与「未完成」区分：此时只能以已入库 K 线为准。
    try:
        if not _eod_marker_is_today(today):
            segments.append("**日终计算状态未知**（以已入库 K 线为准）。")
    except Exception as e:
        log.warning("收盘速览日终状态注记省略: %s", e)

    try:
        diff_segment = _render_diff(today)
        if diff_segment:
            segments.append(diff_segment)
        else:
            # 信号源整体失败：省略该段但不放弃整张卡片。
            segments.append("（较昨日新增暂不可用）")
    except Exception as e:
        log.warning("收盘速览差分段省略: %s", e)
        segments.append("（较昨日新增暂不可用）")

    return _finish(_header("收盘速览", params, today), segments)
