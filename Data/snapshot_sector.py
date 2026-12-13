# -*- coding: utf-8 -*-
"""板块每日快照：当日资金 + 3/5/10 日涨跌与净流入落 ``sector_daily``。

数据来自麦蕊四个接口（``_raw/实测记录-phase2接口.md`` §2.4）：

======================  ==================  ==========================
接口                     ``sector_type``     提供列
======================  ==================  ==========================
``/hibk/gnbk/{lic}``    ``concept``         当日涨跌幅 / 净流入 / 领涨股
``/hibk/zjhhy/{lic}``   ``csrc_industry``   同上（证监会行业）
``/hizj/bk/{lic}``      ``concept``         ``ac/net/ra`` 的 3/5/10 日
``/hizj/zjh/{lic}``     ``csrc_industry``   同上
======================  ==================  ==========================

口径要点：

- ``sector_code`` 原样保存 ``dm``（实测全为 ``BK####``）。麦蕊概念/行业代码与
  东财 BK 码同源同码（BK0812「贬值受益」双向验证），Phase 7 可直接 join，
  **不做任何改写**。
- ``trade_date`` 取 ``t`` 的日期前缀：``t`` 是数据所属交易日（形如
  ``2026-12-1115:39:57``，日期与时刻之间没有空格），非交易日请求时服务端
  返回的已是前一交易日，因此**不再跑交易日历映射**。
- 四个接口**只有当日快照，无法回补** → 脚本不提供 ``--backfill``。
- 单个接口失败只丢该接口的列（缺失列留 ``None``），不中断整体采集。

用法::

    MAIRUI_LICENCE=<证书> python Data/snapshot_sector.py --date 2026-12-11
    MAIRUI_LICENCE=<证书> python Data/snapshot_sector.py --dry-run
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from collections import Counter

import pandas as pd

# 允许直接运行本脚本（免 PYTHONPATH），与 snapshot_market / sync_sector_map 一致
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ChanAnalyse.DataAPI.DuckStore import DuckStore  # noqa: E402
from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH  # noqa: E402
from ChanAnalyse.DataAPI.mairui_client import MairuiClient  # noqa: E402
from ChanAnalyse.DataAPI.mairui_fields import (  # noqa: E402
    now_beijing_iso,
    num_or_none,
    trade_date_of,
)

log = logging.getLogger("snapshot_sector")

#: 证书环境变量（绝不写入代码/日志）。
_LICENCE_ENV = "MAIRUI_LICENCE"

#: 表名（DuckStore 白名单内，主键 ``(trade_date, sector_type, sector_code)``）。
_TABLE = "sector_daily"

#: 数据来源标记。
_SOURCE = "mairui"

#: ``--date`` 只接受 ``YYYY-MM-DD``。
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: 当日快照端点：路由 → sector_type（路由末尾拼 licence）。
_QUOTE_ROUTES = (
    ("concept", "/hibk/gnbk/"),
    ("csrc_industry", "/hibk/zjhhy/"),
)

#: 3/5/10 日端点：路由 → sector_type。
_PERIOD_ROUTES = (
    ("concept", "/hizj/bk/"),
    ("csrc_industry", "/hizj/zjh/"),
)

#: 合并行的初始列（除主键 / 来源 / 采集时刻外全部先置 ``None``）。
_ROW_TEMPLATE = {
    "sector_name": None,
    "change_pct": None,
    "net_inflow": None,
    "net_inflow_rate": None,
    "leader_code": None,
    "leader_name": None,
    "leader_rate": None,
    "ac3": None,
    "net3": None,
    "ra3": None,
    "ac5": None,
    "net5": None,
    "ra5": None,
    "ac10": None,
    "net10": None,
    "ra10": None,
}


# ---------------------------------------------------------------- 取数
def _licence_of(client) -> str:
    """从 client（生产为 ``MairuiClient``）或环境变量取证书。"""
    licence = getattr(client, "licence", None) or getattr(client, "_licence", None)
    if licence:
        return str(licence).strip()
    return (os.environ.get(_LICENCE_ENV) or "").strip()


def _text(value) -> str | None:
    """文本字段去空白；空串 / ``None`` 归一为 ``None``。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _rows_of(data) -> list[dict]:
    """接口返回归一为 ``list[dict]``；非数组视为该接口无数据。"""
    if isinstance(data, dict):
        log.warning("板块接口返回对象而非数组，按无数据处理：%r", data)
        return []
    if not isinstance(data, list):
        return []
    return [row for row in data if isinstance(row, dict)]


def _fetch(client, route: str, licence: str) -> list[dict]:
    """取单个接口，**每接口一次请求**；失败只丢该接口的列（不抛）。"""
    path = f"{route}{licence}"
    try:
        data = client.get(path)
    except Exception as exc:  # noqa: BLE001 - 快照允许失败开放，单接口失败不中断
        log.warning("板块接口取数失败，丢弃该接口的列：%s（%s）", route, exc)
        return []
    return _rows_of(data)


def _merge_quote(item: dict, raw: dict) -> None:
    """``/hibk/*`` 行 → 当日列与领涨股。"""
    if item["sector_name"] is None:
        item["sector_name"] = _text(raw.get("mc"))
    item["change_pct"] = num_or_none(raw.get("zdf"))
    item["net_inflow"] = num_or_none(raw.get("jlr"))
    item["net_inflow_rate"] = num_or_none(raw.get("jlrl"))
    # 领涨股代码原样保存（个股代码归一属 Phase 2.4 的口径，本表不越界）。
    item["leader_code"] = _text(raw.get("lzgdm"))
    item["leader_name"] = _text(raw.get("lzgmc"))
    item["leader_rate"] = num_or_none(raw.get("lzgjlrl"))


def _merge_period(item: dict, raw: dict) -> None:
    """``/hizj/*`` 行 → 3/5/10 日涨跌幅与净流入。"""
    if item["sector_name"] is None:
        item["sector_name"] = _text(raw.get("mc"))
    for horizon in (3, 5, 10):
        item[f"ac{horizon}"] = num_or_none(raw.get(f"ac{horizon}"))
        item[f"net{horizon}"] = num_or_none(raw.get(f"net{horizon}"))
        item[f"ra{horizon}"] = num_or_none(raw.get(f"ra{horizon}"))


def _new_item(sector_type: str, sector_code: str) -> dict:
    return {"sector_type": sector_type, "sector_code": sector_code, **_ROW_TEMPLATE}


def _resolve_trade_date(dates: list[str], requested: str | None) -> str | None:
    """按数据自身的 ``t`` 定交易日；四个接口不一致时取最多数并 warning。

    数据是事实：调用方传入的日期只用于对账，若与 ``t`` 不符则记 warning，
    仍按数据日期落库（返回值里也保留该日期）。
    """
    if not dates:
        return None
    counts = Counter(dates)
    data_date = counts.most_common(1)[0][0]
    if len(counts) > 1:
        log.warning(
            "板块接口返回的交易日不一致：%s，取最多数 %s",
            dict(counts),
            data_date,
        )
    if requested and requested != data_date:
        log.warning(
            "调用方指定交易日 %s 与数据自身 t 的日期 %s 不一致，按数据日期落库",
            requested,
            data_date,
        )
    return data_date


# ---------------------------------------------------------------- 采集
def collect_sector_daily(
    client, trade_date: str | None = None
) -> list[dict]:
    """采集四接口并合并为 ``sector_daily`` 行（每板块一行）。

    :param client: ``MairuiClient`` 或同接口的假对象（测试注入）。
    :param trade_date: 期望交易日 ``YYYY-MM-DD``；仅用于对账，实际以数据
        ``t`` 的日期为准（不一致时 warning 并按数据落库）。
    :return: 每行含 ``trade_date`` / ``sector_type`` / ``sector_code`` 主键与
        当日、3/5/10 日列；取不到的列与失败接口的列为 ``None``。
        没有任何可用数据时返回 ``[]``。
    """
    licence = _licence_of(client)
    merged: dict[tuple[str, str], dict] = {}
    dates: list[str] = []

    def absorb(route_pairs, merger) -> None:
        for sector_type, route in route_pairs:
            for raw in _fetch(client, route, licence):
                raw_date = trade_date_of(raw.get("t"))
                if raw_date:
                    dates.append(raw_date)
                code = _text(raw.get("dm"))
                if not code:
                    continue
                item = merged.setdefault(
                    (sector_type, code), _new_item(sector_type, code)
                )
                merger(item, raw)

    # 先当日列、再 3/5/10 日列：后者的 mc 只在当日接口失败时兜底板块名。
    absorb(_QUOTE_ROUTES, _merge_quote)
    absorb(_PERIOD_ROUTES, _merge_period)

    data_date = _resolve_trade_date(dates, trade_date)
    if data_date is None:
        log.warning("板块接口未返回任何可解析的交易日（t），不落库")
        return []

    collected_at = now_beijing_iso()
    rows = []
    for item in merged.values():
        item["trade_date"] = data_date
        item["source"] = _SOURCE
        item["collected_at"] = collected_at
        rows.append(item)
    # 稳定输出（dry-run 可复核、落库顺序可复现）。
    rows.sort(key=lambda row: (row["sector_type"], row["sector_code"]))
    return rows


# ---------------------------------------------------------------- 入口
def build_arg_parser() -> argparse.ArgumentParser:
    """脚本参数。**不提供 ``--backfill``**：三接口只有当日快照，无法回补。"""
    parser = argparse.ArgumentParser(
        description="板块每日快照落库（当日 + 3/5/10 日涨跌与净流入）"
    )
    parser.add_argument(
        "--date",
        default=None,
        help="期望交易日 YYYY-MM-DD（可选；实际以接口 t 的日期为准）",
    )
    parser.add_argument(
        "--db-path",
        default=DEFAULT_DB_PATH,
        help=f"DuckDB 库路径（默认 {DEFAULT_DB_PATH}）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只采集并打印统计，不写库",
    )
    return parser


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    licence = (os.environ.get(_LICENCE_ENV) or "").strip()
    if not licence:
        log.error("缺少环境变量 %s（麦蕊证书）", _LICENCE_ENV)
        return 2
    if args.date and not _DATE_RE.match(args.date):
        log.error("--date 需为 YYYY-MM-DD，收到：%r", args.date)
        return 2

    client = MairuiClient(licence)
    rows = collect_sector_daily(client, args.date)
    if not rows:
        log.error("未取到任何板块数据（四个接口均失败或无数据）")
        return 1

    counts = Counter(row["sector_type"] for row in rows)
    summary = "，".join(f"{name}={count}" for name, count in sorted(counts.items()))
    trade_date = rows[0]["trade_date"]

    if args.dry_run:
        log.info(
            "dry-run：trade_date=%s 共 %d 行（%s），未写库",
            trade_date,
            len(rows),
            summary,
        )
        return 0

    written = DuckStore(args.db_path).upsert(_TABLE, pd.DataFrame(rows))
    log.info(
        "板块快照落库 %d 行：trade_date=%s（%s）→ %s",
        written,
        trade_date,
        summary,
        args.db_path,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
