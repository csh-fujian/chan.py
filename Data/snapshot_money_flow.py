# -*- coding: utf-8 -*-
"""个股资金日序列表 ``money_flow_daily`` 的采集脚本。

两条数据路径
------------

1. **当日截面**（``collect_daily_cross_section``）：

   - 全市场总净流入取 ``/higg/jlr/``（``net_inflow``）与 ``/higg/jlrl/``
     （``net_inflow_rate``），各请求 1 次，**独立口径**，不与主力混用；
   - 主力/散户逐股取 ``/hsstock/history/transaction/{code}/``（``st`` = ``et``
     = 目标日），用与历史回补**同一个** ``_transaction_row`` 自算；
   - ``main_streak_days`` 取 ``/hizj/lxlr/`` 的 ``ts``（``ts > 1000`` 视为脏值
     落 ``None``），只落在 ``lxlr`` 自己 ``t`` 的那一日。

   **交易日按来源各自定，绝不跨源投票**：排名接口与 ``lxlr`` 无日期参数，永远
   返回服务端最新交易日；``transaction`` 按入参 ``st``/``et`` 返回。行以
   ``(trade_date, code)`` 为键，**每个来源用它自己的 ``t``**。两种错误实现都已
   踩过：把入参直接写进主键会把截面标错日期并覆盖同键历史行；「取众数」又把
   两个语义不同的来源混进同一个池子，排名接口（数千行）在计数上压倒
   ``transaction``（每只 1 行），``--date`` 补跑时历史日数据仍被改写成最新日。

2. **历史回补**（``backfill_from_transaction``）：只对给定股池逐只调
   ``/hsstock/history/transaction/{code}/{licence}``，``st`` / ``et`` **必须
   成对**（单侧 422），单次区间不超过 365 自然日，按窗口分片；响应里缺失的
   交易日自然跳过。全市场回补成本过高，**不提供全市场历史**。

列语义
------

- ``main_net_inflow``：主力净流入额（元）。**当日与历史一律自算**主动大单 +
  特大单的买卖差：``(zmbdd + zmbtd) − (zmsdd + zmstd)``（取值优先 ``cje``，
  缺失时用 ``cjzl``，两者实测相等）。两条已实测的理由：

  1. ``jlrddcjzl`` / ``jlrcddcjzl`` **不可用**——后者恒 0；前者 24 个交易日只有
     13 天有值，量级与 ``zm*`` 成交额差 40 倍，2026-12-11 更是与自算值符号相反；
  2. 被动侧 ``bdmb`` / ``bdms`` 是同一笔成交的另一侧（``bdmb ≡ zms``、
     ``bdms ≡ zmb``），混入后买卖差恒为 0。

  ``/higg/zljlr/`` 的 ``zljlr`` 实测与自算值比值 0.18–3.87，**不能**当主力净额。
  口径出处：``_raw/实测记录-phase2接口.md`` §2.8 / §2.14。

- ``main_net_inflow_rate``：主力净流入率（百分数，11.55 = 11.55%）。**自算**：
  ``main_net_inflow ÷ turnover × 100``，其中 ``turnover`` = 主动买四档合计
  ``zmbtd + zmbdd + zmbzd + zmbxd``。每笔成交恰有一个主动侧，故主动买合计即该
  股当日成交额，与 ``WebAPI/bsp_context.py`` 契约「主力净流入 / 成交额」一致。
  ``transaction`` 没有官方率字段，早期取 ``/higg/zljlrl/`` 的 ``zljlrl`` 已随
  口径裁定废弃。**本列不能留空**：为 ``None`` 时 ``WebAPI/bsp_context.py`` 与
  ``WebAPI/screening/strategies.py`` 资金轴会静默少分（分别占 4/15 与 6/20）。
- ``retail_net_inflow``：散户净流入额。自算 ``(zmbzd + zmbxd) − (zmszd + zmsxd)``
  （主动中单 + 小单买卖差）。
- ``retail_net_inflow_rate``：散户净流入率（百分数）。算法同
  ``main_net_inflow_rate``，分子换成 ``retail_net_inflow``。当前无消费方。
- ``net_inflow`` / ``net_inflow_rate``：**全市场总净流入**（``/higg/jlr|jlrl/``），
  与主力口径实测比值 0.18–3.87 不稳定，两套口径不可混用、不可相加。
- ``main_streak_days``：主力连续净流入天数，**正数=连续流入、负数=连续流出**。
  当日取 ``lxlr`` 的 ``ts``；历史由本次回补序列自算，只覆盖回补区间内可见的
  连续段（区间起点若处于连续段中间，计数从区间首日开始）。
- ``raw_main_buy`` / ``raw_main_sell``：主动大单 + 特大单的买入 / 卖出原始额。
  ``main_net_inflow = raw_main_buy − raw_main_sell``。
- ``source``：``higg_ranking``（只有总口径列）或 ``transaction``（含主力/散户）。
- ``collected_at``：本进程采集时刻（ISO 文本，北京时间）。

**股池口径**：当日主力/散户与历史回补都只覆盖 ``--codes-file`` / ``--codes``；
两者都未给时回退到 DuckDB ``kline`` 表最近活跃的 ``DEFAULT_MAX_CODES`` 只。
日终链路 ``WebAPI/tasks/eod.py`` 的 ``_run_snapshot_script`` 只传 ``--date``，
不回退会让 ``money_flow_snapshot`` 步骤每天 exit 2。

**迁移（M8 口径裁定，11 列 → 13 列）**：本表新增 ``net_inflow`` / ``net_inflow_rate``。
``DuckStore.ensure_tables`` 只做 ``CREATE TABLE IF NOT EXISTS``，**不会给存量表
加列**；已按 11 列建过 ``money_flow_daily`` 的库，写入时会**显式报错**（不是静默
写坏），需手工 ``ALTER TABLE ... ADD COLUMN`` 或重建该表。

**时效约束**：资金流约 30 分钟滞后，只做日频，不得用于分钟级择时。

用法示例
--------

.. code-block:: bash

    # 不给股池时回退到 DuckDB kline 表（日终链路的实际调用方式）
    python Data/snapshot_money_flow.py --date 2026-12-11 --dry-run
    python Data/snapshot_money_flow.py --date 2026-12-11 \\
        --codes-file Data/ingest_config.all_stocks.json --backfill-days 30
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections import Counter
from datetime import date, timedelta

import pandas as pd

# 允许直接运行本脚本（免 PYTHONPATH），与 snapshot_market / sync_sector_map 一致
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ChanAnalyse.DataAPI.DuckStore import DuckStore  # noqa: E402
from ChanAnalyse.DataAPI.KLineStore import KLineStore, path_available  # noqa: E402
from ChanAnalyse.DataAPI.mairui_client import MairuiClient, MairuiError  # noqa: E402
from ChanAnalyse.DataAPI.mairui_fields import (  # noqa: E402
    int_or_none,
    normalize_stock_code,
    now_beijing_iso,
    num_or_none,
    today_beijing,
    trade_date_of,
)

log = logging.getLogger("snapshot_money_flow")

#: 默认 DuckDB 库路径（与 ``Data/download_kl.py`` 一致）。
DEFAULT_DB_PATH = os.path.join("Data", "kl_store.duckdb")
#: DuckStore 中已注册的表名。
TABLE = "money_flow_daily"
#: 证书环境变量；命令行绝不接收证书参数，避免进入 shell 历史。
LICENCE_ENV = "MAIRUI_LICENCE"
#: 连续净流入天数的脏值阈值（``_raw/实测记录-phase2接口.md`` §2.11 实测 max=5562）。
MAX_STREAK_DAYS = 1000
#: ``transaction`` 单次区间上限（自然日，含首尾）。
MAX_SPAN_DAYS = 365
#: 未显式给股池时从 DuckDB ``kline`` 表回退的代码数上限（与 snapshot_factor 对齐）。
DEFAULT_MAX_CODES = 200
#: 逐股 ``transaction`` 循环的软截止（秒）。日终链路
#: ``WebAPI/tasks/eod.py`` 的 ``SNAPSHOT_TIMEOUT_SECONDS`` 默认 600s，留出余量给
#: 排名接口、``lxlr`` 与写库；超时后停止发新请求并按已有行落库（缺失即 ``None``）。
MAIN_LOOP_BUDGET_SECONDS = 420.0
#: 官方净额与自算净额的告警容差。

#: 全市场总净流入 + 净流入率（**独立口径**，不并入主力列）。
#: 实测（§2.14）：``/higg/zljlr/`` 的 ``zljlr`` 与 ``transaction`` 自算主力净额
#: 比值 0.18–3.87，无稳定关系 —— 主力净额一律由 ``transaction`` 自算。
_NET_INFLOW_PATH = "/higg/jlr/{licence}"
_NET_RATE_PATH = "/higg/jlrl/{licence}"

_STREAK_PATH = "/hizj/lxlr/{licence}"
_TRANSACTION_PATH = "/hsstock/history/transaction/{code}/{licence}"


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """本进程采集时刻（秒级 ISO 文本，统一北京时间）。"""
    return now_beijing_iso()


def _resolve_licence(client, licence: str | None) -> str:
    """证书优先取显式参数，其次客户端自带，最后环境变量；都没有则报错。"""
    for candidate in (
        licence,
        getattr(client, "_licence", None),
        os.environ.get(LICENCE_ENV),
    ):
        text = str(candidate or "").strip()
        if text:
            return text
    raise ValueError(f"缺少麦蕊证书：请设置环境变量 {LICENCE_ENV}")


def _iter_items(data) -> list[dict]:
    """把接口响应摊平成行列表；非预期结构返回空列表（上层决定是否告警）。"""
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _new_row(trade_date: str, code: str, source: str, collected_at: str) -> dict:
    """构造一行完整列（缺失值统一 ``None``，不伪装成 0）。"""
    return {
        "trade_date": trade_date,
        "code": code,
        "main_net_inflow": None,
        "main_net_inflow_rate": None,
        "retail_net_inflow": None,
        "retail_net_inflow_rate": None,
        "net_inflow": None,
        "net_inflow_rate": None,
        "main_streak_days": None,
        "raw_main_buy": None,
        "raw_main_sell": None,
        "source": source,
        "collected_at": collected_at,
    }


def _parse_day(text: str) -> date:
    """解析 ``YYYY-MM-DD`` 或 ``YYYYMMDD``。"""
    clean = str(text).strip().replace("-", "")
    if len(clean) != 8 or not clean.isdigit():
        raise ValueError(f"无法解析日期：{text!r}（支持 YYYY-MM-DD / YYYYMMDD）")
    return date(int(clean[:4]), int(clean[4:6]), int(clean[6:]))


def _iter_windows(start: date, end: date):
    """按 ≤365 自然日切分 ``[start, end]``，产出 ``("YYYYMMDD", "YYYYMMDD")``。"""
    cursor = start
    while cursor <= end:
        stop = min(cursor + timedelta(days=MAX_SPAN_DAYS - 1), end)
        yield cursor.strftime("%Y%m%d"), stop.strftime("%Y%m%d")
        cursor = stop + timedelta(days=1)


def _mairui_stock_code(code: str) -> str:
    """项目格式 ``sz.000001`` → 麦蕊路径格式 ``000001.SZ``。"""
    market, digits = code.split(".", 1)
    return f"{digits}.{market.upper()}"


# ---------------------------------------------------------------------------
# 当日截面
# ---------------------------------------------------------------------------


def collect_daily_cross_section(
    client,
    trade_date: str,
    *,
    codes,
    licence: str | None = None,
) -> list[dict]:
    """采集当日个股资金（主力/散户逐股 ``transaction`` 自算 + 总净流入排名）。

    口径（``_raw/实测记录-phase2接口.md`` §2.8 / §2.14）：

    - 主力净额 = ``(zmbdd+zmbtd) − (zmsdd+zmstd)``，与历史回补**同一个函数**，
      保证同日同源；
    - ``/higg/zljlr/`` 的 ``zljlr`` 实测与 transaction 自算比值 0.18–3.87
      （5 只样本无稳定关系），**不能**当主力净额用；
    - ``net_inflow`` / ``net_inflow_rate`` 取 ``/higg/jlr|jlrl/`` 的总口径，
      独立成列，不与主力混用。

    **交易日按来源各自定**：行以 ``(trade_date, code)`` 为键，排名接口用排名
    接口自己 ``t`` 的众数，``transaction`` 用每行自己的 ``t``，``lxlr`` 的
    ``ts`` 只写进 ``lxlr`` 自己 ``t`` 的那一日。排名接口无日期参数、永远返回
    服务端最新交易日，而 ``transaction`` 按入参返回 —— **两者绝不能混进同一个
    池子取众数**：排名接口数千行会在计数上压倒 ``transaction``（每只 1 行），
    ``--date`` 补跑时历史日数据就会被改写成最新日并覆盖同键历史行。

    :param codes: 股池（项目格式 ``sz.000001``）；主力/散户逐股取数用。
    :param trade_date: 目标交易日，同时是 ``transaction`` 的 ``st``/``et``。
    :return: 按 ``(trade_date, code)`` 升序的行列表；全部接口都失败时返回 ``[]``。
    """
    if not trade_date:
        raise ValueError("collect_daily_cross_section 需要 trade_date")
    licence = _resolve_licence(client, licence)
    collected_at = _now_iso()
    rows: dict[tuple[str, str], dict] = {}

    # 1) 全市场总净流入（各 1 次请求；失败只丢这两列）。
    #    先收集再定日期：排名接口同一次响应只会是同一日，但跨日时取众数并丢弃
    #    少数派，避免把两个交易日的总口径混进同一行。
    ranking_items: list[tuple[str, str, dict]] = []
    for path_template, column in (
        (_NET_INFLOW_PATH, "net_inflow"),
        (_NET_RATE_PATH, "net_inflow_rate"),
    ):
        try:
            data = client.get(path_template.format(licence=licence))
        except MairuiError as exc:
            log.warning("全市场净流入接口失败，%s 留 None：%s", column, exc)
            continue
        for item in _iter_items(data):
            raw_date = trade_date_of(item.get("t"))
            if raw_date is None:
                continue
            ranking_items.append((raw_date, column, item))

    ranking_date = _resolve_data_date(
        [raw_date for raw_date, _, _ in ranking_items], trade_date, "排名接口"
    )
    if ranking_date is not None:
        for raw_date, column, item in ranking_items:
            if raw_date != ranking_date:
                continue
            code = normalize_stock_code(item.get("dm"))
            if code is None:
                continue
            key = (ranking_date, code)
            row = rows.get(key)
            if row is None:
                row = rows[key] = _new_row(
                    ranking_date, code, "higg_ranking", collected_at
                )
            row[column] = num_or_none(
                item.get("jlr" if column == "net_inflow" else "jlrl")
            )

    # 2) 逐股 transaction 自算主力/散户（与历史回补同源同口径）。
    #    每行用它自己的 t 做键，绝不改写成排名接口的日期。
    started = time.monotonic()
    for code in codes:
        if time.monotonic() - started > MAIN_LOOP_BUDGET_SECONDS:
            log.warning(
                "逐股 transaction 超过软截止 %.0fs，停止发新请求（剩余代码留 None）",
                MAIN_LOOP_BUDGET_SECONDS,
            )
            break
        target = normalize_stock_code(code)
        if target is None:
            continue
        path = _TRANSACTION_PATH.format(
            code=_mairui_stock_code(target), licence=licence
        )
        try:
            data = client.get(path, params={"st": trade_date, "et": trade_date})
        except MairuiError as exc:
            log.warning("transaction 当日取数失败，跳过 %s：%s", target, exc)
            continue
        for item in _iter_items(data):
            raw_date = trade_date_of(item.get("t"))
            if not raw_date:
                continue
            try:
                computed = _transaction_row(item, raw_date, target, collected_at)
            except Exception as exc:  # noqa: BLE001 - 单行异常不中断整轮
                log.warning(
                    "transaction 行解析失败，跳过 %s %s：%s", target, raw_date, exc
                )
                continue
            key = (raw_date, target)
            row = rows.get(key)
            if row is None:
                rows[key] = computed
            else:
                # 同日同键才合并：总口径列保留，主力列以 transaction 为准。
                for column in (
                    "main_net_inflow",
                    "main_net_inflow_rate",
                    "retail_net_inflow",
                    "retail_net_inflow_rate",
                    "raw_main_buy",
                    "raw_main_sell",
                ):
                    row[column] = computed[column]
                row["source"] = "transaction"

    if not rows:
        log.warning("当日资金接口未返回任何可解析的行，不落库")
        return []

    _apply_streak_from_lxlr(client, licence, rows, trade_date)
    return [rows[key] for key in sorted(rows)]


def _resolve_data_date(
    dates: list[str], requested: str, source: str = "资金接口"
) -> str | None:
    """在**单一来源内**按数据自身 ``t`` 定交易日；与入参不符时 warning。

    只接受同一来源的日期列表。跨来源混池取众数是已知错标路径（排名接口行数
    压倒逐股 ``transaction``），调用方必须按来源分别调用本函数。
    """
    if not dates:
        return None
    counts = Counter(dates)
    data_date = counts.most_common(1)[0][0]
    if len(counts) > 1:
        log.warning(
            "%s 返回的交易日不一致：%s，取最多数 %s", source, dict(counts), data_date
        )
    if requested and requested != data_date:
        log.warning(
            "%s 指定的交易日 %s 与数据自身 t 的日期 %s 不一致，按数据日期落库",
            source,
            requested,
            data_date,
        )
    return data_date


def _apply_streak_from_lxlr(
    client, licence: str, rows: dict[tuple[str, str], dict], requested: str
) -> None:
    """用 ``/hizj/lxlr/`` 的 ``ts`` 填 ``main_streak_days``；失败开放留 None。

    ``lxlr`` 同样无日期参数，``ts`` 是「截至该日」的连续天数，因此只写进
    ``lxlr`` 自己 ``t`` 的那一日；缺失 ``t`` 时不猜日期，整列留 ``None``。
    """
    try:
        data = client.get(_STREAK_PATH.format(licence=licence))
    except MairuiError as exc:
        log.warning(
            "lxlr 连续净流入不可用（code=%s），main_streak_days 留空", exc.code
        )
        return

    items = _iter_items(data)
    streak_date = _resolve_data_date(
        [
            raw_date
            for raw_date in (trade_date_of(item.get("t")) for item in items)
            if raw_date
        ],
        requested,
        "lxlr",
    )
    if streak_date is None:
        log.warning("lxlr 未返回可解析的交易日（t），main_streak_days 留空")
        return

    for item in items:
        if trade_date_of(item.get("t")) != streak_date:
            continue
        code = normalize_stock_code(item.get("dm"))
        row = rows.get((streak_date, code)) if code is not None else None
        if row is None:
            continue
        ts = int_or_none(item.get("ts"))
        if ts is not None and ts > MAX_STREAK_DAYS:
            log.debug("lxlr ts 脏值截断为 None：code=%s ts=%s", code, ts)
            ts = None
        row["main_streak_days"] = ts


# ---------------------------------------------------------------------------
# 历史回补（transaction）
# ---------------------------------------------------------------------------


def backfill_from_transaction(
    client,
    codes: list[str],
    start: str,
    end: str,
    *,
    licence: str | None = None,
) -> list[dict]:
    """逐股回补 ``transaction`` 日序列（仅股池，不做全市场）。

    ``st`` / ``et`` 必须成对：任一缺失时**不发请求**直接返回空列表；
    单次区间按 ≤365 自然日分片。响应中缺失的交易日不补行。

    :param client: 具备 ``get(path, params)`` 的客户端。
    :param codes: 股票代码列表（``sz.000001`` / ``000001`` / ``000001.SZ`` 均可）。
    :param start: 区间起点 ``YYYY-MM-DD``（或 ``YYYYMMDD``）。
    :param end: 区间终点，同 ``start``。
    :param licence: 证书；省略时同上。
    :return: 按 ``(trade_date, code)`` 升序的行列表。
    :raises ValueError: 日期不可解析或起点晚于终点。
    """
    if not start or not end:
        log.warning(
            "transaction 回补要求 st/et 成对提供（单侧会 422），已跳过且不发请求"
        )
        return []

    start_day = _parse_day(start)
    end_day = _parse_day(end)
    if start_day > end_day:
        raise ValueError(f"回补起点 {start!r} 晚于终点 {end!r}")

    licence = _resolve_licence(client, licence)
    collected_at = _now_iso()
    rows: dict[tuple[str, str], dict] = {}

    for raw_code in codes:
        code = normalize_stock_code(raw_code)
        if code is None:
            log.warning("跳过无法归一的股票代码：%r", raw_code)
            continue
        mairui_code = _mairui_stock_code(code)
        for st, et in _iter_windows(start_day, end_day):
            try:
                data = client.get(
                    _TRANSACTION_PATH.format(code=mairui_code, licence=licence),
                    {"st": st, "et": et},
                )
            except MairuiError as exc:
                # 422/权限类错误重试也不会成功；继续下一只/下一段，绝不重试。
                log.warning(
                    "transaction 回补失败（不重试）：code=%s st=%s et=%s code=%s",
                    code,
                    st,
                    et,
                    exc.code,
                )
                continue

            for item in _iter_items(data):
                trade_date = trade_date_of(item.get("t"))
                if trade_date is None:
                    log.debug("跳过无法解析交易日的 transaction 行：t=%r", item.get("t"))
                    continue
                rows[(trade_date, code)] = _transaction_row(
                    item, trade_date, code, collected_at
                )

    result = [rows[key] for key in sorted(rows)]
    _assign_streaks(result)
    return result


def _amount(item: dict, base: str) -> float | None:
    """取 ``{base}cje``，缺失时回退 ``{base}cjzl``（两者实测相等）。"""
    for suffix in ("cje", "cjzl"):
        key = f"{base}{suffix}"
        if key in item:
            value = num_or_none(item.get(key))
            if value is not None:
                return value
    return None


def _sum_amounts(item: dict, bases) -> float | None:
    """多项求和；任一缺失即返回 ``None``（不把缺失当 0）。"""
    values = [_amount(item, base) for base in bases]
    if any(value is None for value in values):
        return None
    return float(sum(values))


def _net(buy: float | None, sell: float | None) -> float | None:
    """买卖差；任一缺失返回 ``None``。"""
    if buy is None or sell is None:
        return None
    return buy - sell


def _rate(numerator: float | None, turnover: float | None) -> float | None:
    """净流入率（百分数，11.55 = 11.55%）；分母缺失或为 0 时返回 ``None``。"""
    if numerator is None or not turnover:
        return None
    return numerator / turnover * 100.0


def _transaction_row(
    item: dict, trade_date: str, code: str, collected_at: str
) -> dict:
    """把一行 105 字段的 ``transaction`` 归约成落库行。"""
    main_buy = _sum_amounts(item, ("zmbdd", "zmbtd"))
    main_sell = _sum_amounts(item, ("zmsdd", "zmstd"))
    retail_buy = _sum_amounts(item, ("zmbzd", "zmbxd"))
    retail_sell = _sum_amounts(item, ("zmszd", "zmsxd"))

    # 一律用主动买卖差；``jlr*`` 字段实测不可靠，不采用（见模块 docstring）。
    main_net = _net(main_buy, main_sell)
    retail_net = _net(retail_buy, retail_sell)

    # 成交额 = 主动买四档合计。每笔成交恰有一个主动侧，主动买合计即该股当日
    # 成交额（主动卖合计与之相等）。不能加 ``bdm*``：被动侧是同一笔的另一侧。
    turnover = _sum_amounts(item, ("zmbtd", "zmbdd", "zmbzd", "zmbxd"))

    row = _new_row(trade_date, code, "transaction", collected_at)
    row.update(
        main_net_inflow=main_net,
        # 率列必须自算：留 None 会让 bsp_context（4/15）与选股资金轴（6/20）静默少分。
        main_net_inflow_rate=_rate(main_net, turnover),
        retail_net_inflow=retail_net,
        retail_net_inflow_rate=_rate(retail_net, turnover),
        raw_main_buy=main_buy,
        raw_main_sell=main_sell,
    )
    return row


def _assign_streaks(rows: list[dict]) -> None:
    """按 code 的日期序列填 ``main_streak_days``（正=连续流入，负=连续流出）。"""
    by_code: dict[str, list[dict]] = {}
    for row in rows:
        by_code.setdefault(row["code"], []).append(row)

    for code_rows in by_code.values():
        code_rows.sort(key=lambda row: row["trade_date"])
        streak = 0
        previous_sign = 0
        for row in code_rows:
            net = row["main_net_inflow"]
            if net is None:
                # 序列中断：重新起算，避免把不可见的缺失日当成连续。
                streak = 0
                previous_sign = 0
                row["main_streak_days"] = None
                continue
            if net == 0:
                streak = 0
                previous_sign = 0
                row["main_streak_days"] = 0
                continue
            sign = 1 if net > 0 else -1
            streak = streak + 1 if sign == previous_sign else 1
            previous_sign = sign
            row["main_streak_days"] = sign * streak


# ---------------------------------------------------------------------------
# 落库与命令行
# ---------------------------------------------------------------------------


def _merge_rows(historical: list[dict], daily: list[dict]) -> list[dict]:
    """按 ``(trade_date, code)`` 去重；当日截面覆盖同键历史行。"""
    merged: dict[tuple[str, str], dict] = {}
    for row in historical:
        merged[(row["trade_date"], row["code"])] = row
    for row in daily:
        merged[(row["trade_date"], row["code"])] = row
    return [merged[key] for key in sorted(merged)]


def write_rows(db_path: str, rows: list[dict]) -> int:
    """把行写入 ``money_flow_daily``（主键幂等覆盖），返回写入行数。"""
    if not rows:
        log.info("没有可写入的 money_flow_daily 行")
        return 0
    return DuckStore(db_path).upsert(TABLE, pd.DataFrame(rows))


def _default_trade_date() -> str:
    """最近交易日：优先交易日历，不可用时按工作日回退。"""
    today = today_beijing()
    try:
        from ChanAnalyse.DataAPI.IngestUtil import get_calendar

        calendar = get_calendar()
        if calendar is not None:
            session = calendar.date_to_session(pd.Timestamp(today), direction="previous")
            return pd.Timestamp(session).date().isoformat()
    except Exception as exc:  # 失败开放：日历不可用不影响日频快照
        log.warning("交易日历不可用，按工作日回退：%s", exc)
    day = today
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day.isoformat()


def _kline_codes(db_path: str, limit: int) -> list[str]:
    """从 DuckDB ``kline`` 取最近活跃的 ``K_DAY`` 代码（按最新 K 线时间倒序）。

    与 ``Data/snapshot_factor.py`` 的同名回退一致：日终链路不传股池时用库内
    代码表，避免 ``money_flow_snapshot`` 步骤每天 exit 2。
    """
    if not path_available(db_path):
        return []
    store = KLineStore(db_path, read_only=True)
    try:
        rows = store.execute(
            "SELECT code FROM kline WHERE kl_type = 'K_DAY' "
            "GROUP BY code ORDER BY max(time_key) DESC, code LIMIT ?",
            [int(limit)],
        )
    finally:
        store.close()
    seen: set[str] = set()
    result: list[str] = []
    for row in rows:
        code = normalize_stock_code(row[0])
        if code and code not in seen:
            seen.add(code)
            result.append(code)
    return result


def _load_codes(codes_file: str | None, codes_text: str | None) -> list[str]:
    """从逗号分隔文本与/或文本文件读股池（每行一个，``#`` 开头忽略）。"""
    items: list[str] = []
    if codes_text:
        items.extend(part.strip() for part in codes_text.split(","))
    if codes_file:
        with open(codes_file, encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if text and not text.startswith("#"):
                    items.append(text)
    return [item for item in items if item]


def main(argv=None) -> int:
    """命令行入口；返回进程退出码（0 成功、1 采集失败、2 缺证书）。"""
    parser = argparse.ArgumentParser(
        description="采集个股资金日序列并写入 DuckDB（money_flow_daily）"
    )
    parser.add_argument(
        "--date", help="交易日 YYYY-MM-DD（默认最近交易日）"
    )
    parser.add_argument(
        "--db-path", default=DEFAULT_DB_PATH, help="DuckDB 库路径"
    )
    parser.add_argument(
        "--backfill-days",
        type=int,
        default=0,
        help="对 --codes-file/--codes 的股池回补最近 N 个自然日（默认 0 不回补）",
    )
    parser.add_argument(
        "--codes-file",
        help="股池文件（每行一个代码）；未给时回退 DuckDB kline 表",
    )
    parser.add_argument(
        "--codes", help="逗号分隔的股票代码（与 --codes-file 二选一）"
    )
    parser.add_argument("--dry-run", action="store_true", help="只采集不写库")
    parser.add_argument("--verbose", action="store_true", help="打印 DEBUG 日志")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    licence = os.environ.get(LICENCE_ENV, "").strip()
    if not licence:
        log.error("未配置 %s，退出（exit 2）", LICENCE_ENV)
        return 2

    trade_date = args.date or _default_trade_date()
    codes = _load_codes(args.codes_file, args.codes)
    if not codes:
        # 日终链路 WebAPI/tasks/eod.py 的 _run_snapshot_script 只传 --date，
        # 不回退会让 money_flow_snapshot 步骤每天 exit 2。与 snapshot_factor 一致。
        codes = _kline_codes(args.db_path, DEFAULT_MAX_CODES)
        log.info("未显式给股池，回退 DuckDB kline 表：%d 只", len(codes))
    if not codes:
        log.error(
            "没有可用股池：--codes-file / --codes 均未给，且 DuckDB kline 表"
            "（%s）取不到代码。", args.db_path,
        )
        return 2
    # retries=0：逐股 transaction 每只 1 次请求，客户端默认 3 次重试 + 退避
    # 最坏约 55s/只，200 只失败即破万秒，必然撑爆日终 600s 上限；失败开放跳过。
    client = MairuiClient(licence, retries=0)
    try:
        # 当日截面：主力/散户逐股 transaction，总净流入取全市场排名。
        daily_rows = collect_daily_cross_section(
            client, trade_date, codes=codes, licence=licence
        )
        historical_rows: list[dict] = []
        if args.backfill_days > 0:
            end = date.fromisoformat(trade_date)
            start = end - timedelta(days=args.backfill_days - 1)
            historical_rows = backfill_from_transaction(
                client,
                codes,
                start.isoformat(),
                end.isoformat(),
                licence=licence,
            )
    except (MairuiError, ValueError) as exc:
        log.error("采集失败：%s", exc)
        return 1

    rows = _merge_rows(historical_rows, daily_rows)
    log.info(
        "money_flow_daily：当日 %d 行，历史 %d 行，合并 %d 行（date=%s）",
        len(daily_rows),
        len(historical_rows),
        len(rows),
        trade_date,
    )
    if args.dry_run:
        log.info("--dry-run：不写库")
        return 0

    written = write_rows(args.db_path, rows)
    log.info("写入 %s：%d 行", args.db_path, written)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
