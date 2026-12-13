# -*- coding: utf-8 -*-
"""龙虎榜机构席位明细 ``institution_seat_daily`` 的采集脚本（Phase 6 Task 6.2）。

数据源只用 ``/hilh/xwmx/{licence}``（机构席位成交明细）：

- 字段 ``dm`` 代码、``mc`` 名称、``t`` 交易日期、``buy`` 机构席位买入额（万元）、
  ``sell`` 机构席位卖出额（万元）、``type`` 类型；
- 只返回**近 6 个交易日**（实测 2026-12-04 ~ 2026-12-11；文档写「近五个」，
  以实测为准），没有按日期/按代码的回补通道（实测 7 个候选形态全部 HTTP 422）；
- 同股同日可能有**多行**（``type`` 不同，实测最多 2 行）→ 主键
  ``(trade_date, code, seat_type)``，否则会互相覆盖。

**为什么不用 ``/hilh/jgxw/``（机构席位追踪）**：实测 ``be`` 在 n=5/10/30/60
下恒为 0、``ende != be - se``（79/79 全部不符）、且与 ``xwmx`` 明细对不上账，
字段语义不可信。完整证据见 ``调研与需求分析/_raw/实测记录-龙虎榜.md`` §2.4。

**历史深度**：接口没有回补通道，每次运行只能 upsert 返回的近 6 个交易日；
更早历史靠每日累积。因此 Task 6.2 的「净买入突增」在初始阶段必然大量
``样本不足``，这是预期行为，不是缺陷。

用法::

    export MAIRUI_LICENCE=...
    PYTHONPATH=. python Data/snapshot_institution.py --date 2026-12-11 --dry-run
    PYTHONPATH=. python Data/snapshot_institution.py --date 2026-12-11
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

log = logging.getLogger("snapshot_institution")

#: 默认 DuckDB 库路径（与其它日频快照一致）。
DEFAULT_DB_PATH = os.path.join("Data", "kl_store.duckdb")
#: DuckStore 中已注册的表名。
TABLE = "institution_seat_daily"
#: 落库 source 字段（明确是龙虎榜机构席位成交明细，不是 jgxw 追踪）。
SOURCE = "mairui_xwmx"
#: 证书环境变量；命令行绝不接收证书参数，避免进入 shell 历史。
LICENCE_ENV = "MAIRUI_LICENCE"
#: 机构席位成交明细路径（无参数，仅近 6 个交易日）。
SEAT_DETAIL_PATH = "/hilh/xwmx/{licence}"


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


# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------


def collect_seats(
    client,
    *,
    licence: str | None = None,
    end_date: str | None = None,
) -> list[dict]:
    """拉取近 6 个交易日的机构席位明细，返回落库形态的行（万元）。

    ``end_date`` 是**前视防护上界**（通常为日终的 ``--date``）：接口可能返回
    比它更晚的日期，一律丢弃。缺省不设上界。

    字段缺失处理（宁缺勿造）：

    - ``dm`` 归一失败 / ``t`` 不可解析 / ``type`` 缺失 → 整行跳过；
    - ``buy`` 或 ``sell`` 任一不可解析 → 整行跳过（缺一侧就无法算净额，
      不把缺失伪装成 0）。

    重复行处理（实测依据：``_raw/实测记录-龙虎榜.md`` §2.5）：

    - 同一笔成交会以**多个 ``type`` 标签重复出现**（实测 8 组同股同日多行，
      金额全部完全相同，含跨 type），`type` 是标签而不是互斥席位分类 →
      按 ``(trade_date, code, buy, sell)`` 折叠成一条，计数 ``duplicate``；
      **不相加**（相加会把净买入/卖出额直接翻倍）；
    - 同 ``(trade_date, code, seat_type)`` 且金额不同（实测未出现）→ 主键
      无法同时保留，保留最后一条、计数 ``conflict`` 告警；
    - 同股同日若最终仍有**不同金额**的多条（实测未出现，可能是真实的多笔
      席位成交）→ 全部保留并计数 ``conflict``，由判定层求和。
    """
    licence = _resolve_licence(client, licence)
    payload = client.get(SEAT_DETAIL_PATH.format(licence=licence))
    items = _iter_items(payload)
    if not items:
        log.warning("机构席位成交明细返回空（%s）", SEAT_DETAIL_PATH)
        return []

    collected_at = _now_iso()
    skipped = {
        "code": 0,
        "date": 0,
        "type": 0,
        "amount": 0,
        "future": 0,
        "duplicate": 0,
        "conflict": 0,
    }
    candidates: dict[tuple[str, str, int], dict] = {}

    for item in items:
        code = normalize_stock_code(item.get("dm"))
        trade_date = trade_date_of(item.get("t"))
        seat_type = int_or_none(item.get("type"))
        buy = num_or_none(item.get("buy"))
        sell = num_or_none(item.get("sell"))

        if code is None:
            skipped["code"] += 1
            continue
        if trade_date is None:
            skipped["date"] += 1
            continue
        if seat_type is None:
            skipped["type"] += 1
            continue
        if buy is None or sell is None:
            skipped["amount"] += 1
            continue
        if end_date and trade_date > str(end_date)[:10]:
            skipped["future"] += 1
            continue

        key = (trade_date, code, seat_type)
        existing = candidates.get(key)
        if existing is not None:
            if existing["buy_amount"] == buy and existing["sell_amount"] == sell:
                skipped["duplicate"] += 1
            else:
                skipped["conflict"] += 1
        candidates[key] = _build_row(
            trade_date, code, seat_type, buy, sell, collected_at
        )

    # 跨 type 折叠：金额完全相同的行是同一笔成交的多标签视图。
    collapsed: dict[tuple[str, str, float, float], dict] = {}
    for row in sorted(
        candidates.values(),
        key=lambda item: (
            item["trade_date"],
            item["code"],
            item["seat_type"],
        ),
    ):
        view = (
            row["trade_date"],
            row["code"],
            row["buy_amount"],
            row["sell_amount"],
        )
        if view in collapsed:
            skipped["duplicate"] += 1
            continue
        collapsed[view] = row

    # 同股同日最终仍有不同金额：保留并在计数里体现（判定层会求和）。
    per_stock: dict[tuple[str, str], set] = {}
    for row in collapsed.values():
        per_stock.setdefault((row["trade_date"], row["code"]), set()).add(
            (row["buy_amount"], row["sell_amount"])
        )
    skipped["conflict"] += sum(
        1 for views in per_stock.values() if len(views) > 1
    )

    if any(skipped.values()):
        log.warning("机构席位明细有跳过/去重行：%s", skipped)
    return sorted(
        collapsed.values(),
        key=lambda item: (
            item["trade_date"],
            item["code"],
            item["seat_type"],
        ),
    )


def _build_row(
    trade_date: str,
    code: str,
    seat_type: int,
    buy: float,
    sell: float,
    collected_at: str,
) -> dict:
    """构造一行完整列（``net_amount = buy - sell``，单位万元）。"""
    return {
        "trade_date": trade_date,
        "code": code,
        "seat_type": seat_type,
        "buy_amount": buy,
        "sell_amount": sell,
        "net_amount": buy - sell,
        "source": SOURCE,
        "collected_at": collected_at,
    }


def write_rows(db_path: str, rows: list[dict]) -> int:
    """把行写入 ``institution_seat_daily``（主键幂等覆盖），返回写入行数。"""
    if not rows:
        log.info("没有可写入的 institution_seat_daily 行")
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


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_iso_date(text: str) -> str:
    """校验 ``--date`` 为 ``YYYY-MM-DD``；非法时 argparse 直接退出 2。

    前视防护靠字符串比较 ``trade_date > end_date``，非 ISO 值（如
    ``2026/12/11``）会静默失效，必须在入口拦住。
    """
    try:
        return date.fromisoformat(str(text).strip()).isoformat()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--date 需要 YYYY-MM-DD，收到：{text!r}"
        ) from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="采集龙虎榜机构席位明细并写入 DuckDB institution_seat_daily 表"
    )
    parser.add_argument(
        "--date",
        type=_parse_iso_date,
        help="前视防护上界（YYYY-MM-DD）；缺省取最近交易日。接口固定返回近 6 个交易日",
    )
    parser.add_argument(
        "--db-path",
        default=DEFAULT_DB_PATH,
        help=f"DuckDB 路径（默认 {DEFAULT_DB_PATH}）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只采集并打印统计，不写库")
    parser.add_argument("--verbose", action="store_true", help="打印 DEBUG 日志")
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行入口；返回进程退出码（0 成功/空数据，1 请求失败，2 配置错误）。"""
    args = _build_parser().parse_args(argv)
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
        rows = collect_seats(client, licence=licence, end_date=trade_date)
    except (MairuiError, ValueError) as exc:
        log.error("采集失败：%s", exc)
        return 1

    if not rows:
        log.warning("institution_seat_daily：没有可落库行（end_date=%s）", trade_date)
        return 0

    dates = sorted({row["trade_date"] for row in rows})
    log.info(
        "institution_seat_daily：%d 行，覆盖 %d 个交易日（%s..%s），end_date=%s",
        len(rows),
        len(dates),
        dates[0],
        dates[-1],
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
