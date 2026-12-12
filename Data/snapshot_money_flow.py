# -*- coding: utf-8 -*-
"""个股资金日序列表 ``money_flow_daily`` 的采集脚本。

两条数据路径
------------

1. **当日截面**（``collect_daily_cross_section``）：4 个全市场排名接口各请求
   1 次（``/higg/zljlr/`` 主力净额、``/higg/zljlrl/`` 主力净流入率、
   ``/higg/shzlr/`` 散户净额、``/higg/shjlrl/`` 散户净流入率），按
   ``normalize_stock_code`` 归一后的 ``(trade_date, code)`` 合并成一行；
   ``main_streak_days`` 取 ``/hizj/lxlr/`` 的 ``ts``（连续净流入天数，
   ``ts > 1000`` 视为脏值落 ``None``）。接口里的 ``hsl`` / ``cje`` / ``lczj``
   实测恒为 0，**不落库**。

2. **历史回补**（``backfill_from_transaction``）：只对给定股池逐只调
   ``/hsstock/history/transaction/{code}/{licence}``，``st`` / ``et`` **必须
   成对**（单侧 422），单次区间不超过 365 自然日，按窗口分片；响应里缺失的
   交易日自然跳过。全市场回补成本过高，**不提供全市场历史**。

列语义
------

- ``main_net_inflow``：主力净流入额（元）。当日取 ``zljlr``；历史优先取
  ``jlrddcjzl + jlrcddcjzl``（大单 + 特大单净额），但正式证书实测该两列
  在 ``transaction`` 中恒为 0，此时回退为**主动大单 + 主动特大单**的
  买卖差：``(zmbdd + zmbtd) − (zmsdd + zmstd)``（取值优先 ``cje``，
  缺失时用 ``cjzl``，两者实测相等）。被动侧 ``bdmb`` / ``bdms`` 是同一笔
  成交的另一侧（``bdmb ≡ zms``、``bdms ≡ zmb``），混入后买卖差恒为 0，
  因此不参与主力净额计算。
- ``main_net_inflow_rate``：主力净流入率（百分数，11.55 = 11.55%）。当日取
  ``zljlrl``；``transaction`` 没有历史率，恒为 ``None``。
- ``retail_net_inflow``：散户净流入额。当日取 ``shjlr``；历史自算
  ``(zmbzd + zmbxd) − (zmszd + zmsxd)``（主动中单 + 小单买卖差）。
- ``retail_net_inflow_rate``：散户净流入率（百分数）。当日取 ``shjlrl``；
  历史不可得，恒为 ``None``。
- ``main_streak_days``：主力连续净流入天数，**正数=连续流入、负数=连续流出**。
  当日取 ``lxlr`` 的 ``ts``；历史（以及 ``lxlr`` 不可用时）由本次回补序列
  自算，只覆盖回补区间内可见的连续段（区间起点若处于连续段中间，计数从
  区间首日开始）。
- ``raw_main_buy`` / ``raw_main_sell``：主动大单 + 特大单的买入 / 卖出原始额。
  未采用官方 ``jlr*`` 时 ``main_net_inflow = raw_main_buy − raw_main_sell``；
  采用官方净额时若与主动买卖差偏差超过 1%，记 warning 但仍按 ``jlr*`` 落库。
- ``source``：``higg_ranking``（当日排名接口）或 ``transaction``（历史回补）。
- ``collected_at``：本进程采集时刻（ISO 文本）。

**股池口径**：历史回补只覆盖 ``--codes-file`` / ``--codes`` 给出的股池；
表内同日不同来源的行以当日截面优先（当日截面有净流入率与 ``lxlr`` 的
``ts``，信息更全）。

**时效约束**：资金流约 30 分钟滞后，只做日频，不得用于分钟级择时。

用法示例
--------

.. code-block:: bash

    python Data/snapshot_money_flow.py --date 2026-12-11 --dry-run
    python Data/snapshot_money_flow.py --date 2026-12-11 \\
        --codes-file Data/ingest_config.all_stocks.json --backfill-days 30
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta

import pandas as pd

from ChanAnalyse.DataAPI.DuckStore import DuckStore
from ChanAnalyse.DataAPI.mairui_client import MairuiClient, MairuiError
from ChanAnalyse.DataAPI.mairui_fields import (
    int_or_none,
    normalize_stock_code,
    num_or_none,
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
#: 官方净额与自算净额的告警容差。
WARN_TOLERANCE = 0.01

#: 当日截面：4 个排名接口各 1 次（路径模板、列分组、响应字段名）。
_RANKING_CALLS = (
    ("/higg/zljlr/{licence}", "main_net", "zljlr"),
    ("/higg/zljlrl/{licence}", "main_rate", "zljlrl"),
    ("/higg/shzlr/{licence}", "retail_net", "shjlr"),
    ("/higg/shjlrl/{licence}", "retail_rate", "shjlrl"),
)

#: 列分组 → 落库列名。
_GROUP_COLUMNS = {
    "main_net": "main_net_inflow",
    "main_rate": "main_net_inflow_rate",
    "retail_net": "retail_net_inflow",
    "retail_rate": "retail_net_inflow_rate",
}

_STREAK_PATH = "/hizj/lxlr/{licence}"
_TRANSACTION_PATH = "/hsstock/history/transaction/{code}/{licence}"


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """本进程采集时刻（秒级 ISO 文本）。"""
    return datetime.now().isoformat(timespec="seconds")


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
    licence: str | None = None,
) -> list[dict]:
    """采集当日个股资金截面（4 个排名接口各 1 次）。

    :param client: 具备 ``get(path)`` 的客户端（生产为 ``MairuiClient``）。
    :param trade_date: 交易日 ``YYYY-MM-DD``；直接写入 ``trade_date`` 列
        （接口无日期参数，返回的就是服务端最新交易日，实测 ``t`` 即该日）。
    :param licence: 证书；省略时依次取客户端 ``_licence`` / ``MAIRUI_LICENCE``。
    :return: 按 ``code`` 升序的行列表，每行含 11 个落库列。
    :raises MairuiError: 任一排名接口失败（截面不完整时不静默写半张表）。
    """
    if not trade_date:
        raise ValueError("collect_daily_cross_section 需要 trade_date")
    licence = _resolve_licence(client, licence)
    collected_at = _now_iso()
    rows: dict[str, dict] = {}

    for path_template, group, field in _RANKING_CALLS:
        data = client.get(path_template.format(licence=licence))
        column = _GROUP_COLUMNS[group]
        for item in _iter_items(data):
            code = normalize_stock_code(item.get("dm"))
            if code is None:
                log.debug("跳过无法归一的代码：dm=%r", item.get("dm"))
                continue
            row = rows.get(code)
            if row is None:
                row = rows[code] = _new_row(
                    trade_date, code, "higg_ranking", collected_at
                )
            row[column] = num_or_none(item.get(field))

    _apply_streak_from_lxlr(client, licence, rows)
    return [rows[code] for code in sorted(rows)]


def _apply_streak_from_lxlr(client, licence: str, rows: dict[str, dict]) -> None:
    """用 ``/hizj/lxlr/`` 的 ``ts`` 填 ``main_streak_days``；失败开放留 None。"""
    try:
        data = client.get(_STREAK_PATH.format(licence=licence))
    except MairuiError as exc:
        log.warning(
            "lxlr 连续净流入不可用（code=%s），main_streak_days 留空", exc.code
        )
        return

    for item in _iter_items(data):
        code = normalize_stock_code(item.get("dm"))
        row = rows.get(code) if code is not None else None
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


def _transaction_row(
    item: dict, trade_date: str, code: str, collected_at: str
) -> dict:
    """把一行 105 字段的 ``transaction`` 归约成落库行。"""
    main_buy = _sum_amounts(item, ("zmbdd", "zmbtd"))
    main_sell = _sum_amounts(item, ("zmsdd", "zmstd"))
    retail_buy = _sum_amounts(item, ("zmbzd", "zmbxd"))
    retail_sell = _sum_amounts(item, ("zmszd", "zmsxd"))

    main_net = _net(main_buy, main_sell)
    official_net = _sum_amounts(item, ("jlrdd", "jlrc"))
    if official_net is not None and official_net != 0.0:
        _warn_if_diverged(main_net, official_net, trade_date, code)
        main_net = official_net

    row = _new_row(trade_date, code, "transaction", collected_at)
    row.update(
        main_net_inflow=main_net,
        retail_net_inflow=_net(retail_buy, retail_sell),
        raw_main_buy=main_buy,
        raw_main_sell=main_sell,
    )
    return row


def _warn_if_diverged(
    calc: float | None, official: float, trade_date: str, code: str
) -> None:
    """官方 ``jlr*`` 与主动买卖差偏差超过 1% 时告警（仍按官方口径落库）。"""
    if calc is None:
        log.warning(
            "transaction 缺少主动买卖字段，无法校验官方主力净额：%s %s",
            trade_date,
            code,
        )
        return
    scale = max(abs(calc), abs(official), 1.0)
    if abs(calc - official) / scale > WARN_TOLERANCE:
        log.warning(
            "transaction 主力净额口径不一致（仍按 jlr* 落库）：%s %s "
            "主动买卖差=%.2f jlr*=%.2f",
            trade_date,
            code,
            calc,
            official,
        )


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
    today = date.today()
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
        "--codes-file", help="股池文件（每行一个代码）"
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
    client = MairuiClient(licence)
    try:
        daily_rows = collect_daily_cross_section(client, trade_date, licence=licence)
        historical_rows: list[dict] = []
        if args.backfill_days > 0:
            codes = _load_codes(args.codes_file, args.codes)
            if not codes:
                log.warning(
                    "--backfill-days 需要 --codes-file 或 --codes，跳过历史回补"
                )
            else:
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
