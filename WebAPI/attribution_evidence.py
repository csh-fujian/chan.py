# -*- coding: utf-8 -*-
"""交易归因的「建仓时点」证据采集（Phase 6 Task 6.5）。

归因 prompt 必须用**建仓当时**的结构 / 资金 / 板块 / 情绪证据，不能用当前值
冒充（前视误导）。本模块按 ``monitor['monitor_start_time'][:10]`` 对应的交易日
读取：

======================  ====================================================
证据                    数据源（全部只读）
======================  ====================================================
``structure``           ``bsp_index`` 中该 ``code`` 在 ``time_key <= 建仓日``
                        的最近一条买卖点（PG，``bsp_store.get_bsp_by_code``）
``money_flow``           ``money_flow_daily`` 中**建仓日当天**的行
                        （``kl_reader.money_flow_snapshot``）
``sector``              该股所属板块在**建仓日当天**的涨跌幅 / 净流入
                        （``stock_store.list_sector_memberships`` +
                        ``kl_reader.sector_daily``）
``sentiment``           ``prediction_event`` 中 ``market_sentiment`` 在
                        ``trade_date <= 建仓日`` 的最近一条判定
``history``             买卖点历史胜率（``signal_store.outcome_summary``，
                        与 ``query_signal_outcome`` 工具同源）
======================  ====================================================

**缺失语义**：每项独立 ``try/except``，取不到就是 ``None``（prompt 写
「当时无该数据」）。这里**绝不回退到最新一行**——``money_flow`` 用精确日
快照而不是 ``money_flow(最近 N 行)``，``sector_daily`` 只读当日截面，
``sentiment`` 用 ``date_to=建仓日`` 封顶。

不新增任何裸 DuckDB 连接：DuckDB 读取全部经 ``signals.kl_reader``，PG 读取
全部经既有 store（``prediction_store`` / ``bsp_store`` / ``stock_store`` /
``signal_store``）。
"""

from __future__ import annotations

import logging

from . import bsp_store, stock_store
from .chan_service import PERIOD_CANONICAL, PERIOD_MAP, period_of_db_name
from .predictions import prediction_store
from .signals import kl_reader, signal_store

log = logging.getLogger("attribution_evidence")

#: 历史胜率使用的信号类别与持有期（与 ``query_signal_outcome`` 工具同源）。
HISTORY_KIND = "bsp"
HISTORY_HORIZON = 5

#: 证据缺失时 prompt 的统一文案（护栏测试钉住）。
MISSING_TEXT = "当时无该数据"


def _num(value) -> float | None:
    """宽容数值化；``None`` / 布尔 / NaN / Inf 一律 ``None``（缺失不是 0）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _int(value) -> int | None:
    number = _num(value)
    return int(number) if number is not None else None


def _entry_day(monitor: dict) -> str:
    """建仓时点对应的**交易日**。

    ``monitor_start_time`` 取前 10 位后，按交易日历归一到「当日或此前最近的
    交易日」：周末/节假日建的监控，资金/板块/结构应取相邻交易日，而不是在
    一个非交易日上精确查询后全部显示「当时无该数据」。日历不可用时按自然日
    失败开放（与其它日频模块同口径）。
    """
    raw = str((monitor or {}).get("monitor_start_time") or "")[:10]
    if not raw:
        return ""
    try:
        import pandas as pd

        from ChanAnalyse.DataAPI.IngestUtil import get_calendar

        calendar = get_calendar()
        if calendar is not None:
            session = calendar.date_to_session(
                pd.Timestamp(raw), direction="previous"
            )
            return pd.Timestamp(session).date().isoformat()
    except Exception as exc:  # noqa: BLE001 - 日历不可用不阻断归因
        log.warning("交易日历不可用，建仓日按自然日回退: %s", exc)
    return raw


def _canonical_kl_type(raw: str) -> str:
    """任意周期写法 → ``bsp_index.kl_type`` 的 canonical 词表（D/W/M/30m…）。

    ``bsp_index`` 由引擎写 canonical（``D``/``30m``），而监控存在用 DuckDB
    枚举名（``K_DAY``）写入的路径（选股器「加入监控」）。不归一的话，
    ``WHERE kl_type IN ('K_DAY')`` 永远命中不了 ``D`` 行，结构证据恒为空。
    """
    value = str(raw or "").strip()
    if not value:
        return ""
    mapped = period_of_db_name(value)  # K_DAY → D
    if mapped:
        return mapped
    kl_type = PERIOD_MAP.get(value)  # D/1d/30m → KL_TYPE
    if kl_type is not None:
        return PERIOD_CANONICAL[kl_type]
    return value


def _structure(code: str, kl_type: str, day: str) -> dict | None:
    """建仓日（含）之前最近一条 ``bsp_index`` 买卖点——当时的结构判断。"""
    if not code or not day:
        return None
    canonical = _canonical_kl_type(kl_type)
    rows = bsp_store.get_bsp_by_code(code, [canonical] if canonical else None) or []
    best: dict | None = None
    best_time = ""
    for row in rows:
        time_key = str(row.get("time_key") or "")[:10]
        if not time_key or time_key > day:
            continue
        if best is None or time_key > best_time:
            best, best_time = row, time_key
    if best is None:
        return None
    return {
        "kl_type": best.get("kl_type"),
        "bsp_type": best.get("bsp_type"),
        "is_buy": best.get("is_buy"),
        "bsp_date": str(best.get("bsp_date") or "")[:10],
        "price": _num(best.get("price")),
        "ladder": best.get("ladder"),
        "entry_point": bool(best.get("entry_point")),
    }


def _money_flow(code: str, day: str) -> dict | None:
    """建仓日**当天**的资金流（精确日截面，不回退到最新值）。"""
    if not code or not day:
        return None
    rows = kl_reader.money_flow_snapshot([code], day) or {}
    row = rows.get(code) if isinstance(rows, dict) else None
    if not isinstance(row, dict):
        return None
    main_net = _num(row.get("main_net_inflow"))
    main_ratio = _num(row.get("main_net_inflow_rate"))
    retail_net = _num(row.get("retail_net_inflow"))
    streak = _int(row.get("main_streak_days"))
    if main_net is None and main_ratio is None and retail_net is None:
        return None
    return {
        "trade_date": str(row.get("trade_date") or day)[:10],
        "main_net": main_net,
        "main_net_ratio": main_ratio,
        "retail_net": retail_net,
        "consecutive_days": streak,
    }


def _sector_members(code: str) -> tuple[set[str], set[str]]:
    """该股所属板块的 ``(sector_code 集合, 板块名集合)``。"""
    memberships = stock_store.list_sector_memberships([code], limit=3).get(code) or []
    codes = {
        str(item.get("sector_code"))
        for item in memberships
        if item.get("sector_code")
    }
    names = {
        str(item.get("sector_name"))
        for item in memberships
        if item.get("sector_name")
    }
    if not codes and not names:
        # sector_map 未同步时回退 akshare 旧行业名（与 incremental_engine 同口径）
        names = set(bsp_store.get_industries_for_codes([code], limit=3).get(code) or [])
    return codes, names


def _sector(code: str, day: str) -> dict | None:
    """建仓日**当天**（精确）所属板块的截面。"""
    if not code or not day:
        return None
    rows = kl_reader.sector_daily(day) or []
    if not rows:
        return None
    codes, names = _sector_members(code)
    if not codes and not names:
        return None
    picked: list[dict] = []
    for row in rows:
        row_code = str(row.get("sector_code") or "")
        row_name = str(row.get("sector_name") or "")
        if (row_code and row_code in codes) or (row_name and row_name in names):
            picked.append(
                {
                    "sector_type": row.get("sector_type"),
                    "sector_code": row_code,
                    "sector_name": row_name,
                    "change_pct": _num(row.get("change_pct")),
                    "net_inflow": _num(row.get("net_inflow")),
                }
            )
        if len(picked) >= 3:
            break
    if not picked:
        return None
    return {"trade_date": str(day)[:10], "items": picked}


def _sentiment(day: str) -> dict | None:
    """不晚于建仓日的最近一条市场情绪判定（``date_to`` 封顶，不读未来）。"""
    if not day:
        return None
    result = prediction_store.list_events(
        kind="market_sentiment", date_to=day, page_size=1
    ) or {}
    items = result.get("items") or []
    if not items:
        return None
    event = items[0]
    return {
        "trade_date": str(event.get("trade_date") or "")[:10],
        "verdict": event.get("verdict"),
        "score": _int(event.get("score")),
        "qual": event.get("qual"),
    }


def _history() -> dict | None:
    """买卖点（bsp）T+5 历史胜率——与 ``query_signal_outcome`` 同源。"""
    summary = signal_store.outcome_summary(HISTORY_KIND, HISTORY_HORIZON)
    if not summary or not summary.get("samples"):
        return None
    return {
        "kind": HISTORY_KIND,
        "horizon": HISTORY_HORIZON,
        "samples": int(summary.get("samples") or 0),
        "with_return": int(summary.get("with_return") or 0),
        "win_rate": _num(summary.get("win_rate")),
        "avg_return_pct": _num(summary.get("avg_return_pct")),
        "avg_excess_pct": _num(summary.get("avg_excess_pct")),
    }


def collect_entry_evidence(monitor: dict) -> dict:
    """按建仓时点采集归因证据；每项独立失败开放，取不到为 ``None``。

    返回 ``{trade_date, structure, money_flow, sector, sentiment, history}``。
    任何单项读取异常只影响该项（记 warning），本函数不抛异常。
    """
    monitor = monitor if isinstance(monitor, dict) else {}
    day = _entry_day(monitor)
    code = str(monitor.get("code") or "").strip()
    kl_type = str(monitor.get("kl_type") or "").strip()

    def safe(name: str, func, *args):
        try:
            return func(*args)
        except Exception as e:  # noqa: BLE001 - 单轴失败不能影响归因主流程
            log.warning("归因证据读取失败（%s 置空）: %s", name, type(e).__name__)
            return None

    return {
        "trade_date": day,
        "structure": safe("structure", _structure, code, kl_type, day),
        "money_flow": safe("money_flow", _money_flow, code, day),
        "sector": safe("sector", _sector, code, day),
        "sentiment": safe("sentiment", _sentiment, day),
        "history": safe("history", _history),
    }
