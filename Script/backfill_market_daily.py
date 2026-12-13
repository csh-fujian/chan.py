# -*- coding: utf-8 -*-
"""回补 ``market_daily`` + ``limit_pool_daily`` 历史（Task 2.2 / 4.0 的采集函数逐日重放）。

为什么需要：``market_daily`` 的字段（涨跌家数、连板高度、封成比均值）在
Phase 3.3 的滚动分位里要用历史窗口，而日常采集只写当日。股池接口实测可
回溯 ≥1500 自然日（``_raw/实测记录-phase2接口.md`` §2.3），因此可以回补。

``limit_pool_daily``（Task 4.0 的逐股明细）**必须一起回补**：4.1 的「涨停聚集
轴」「情绪轴」与 4.3 的分歧判定都读它，只补 ``market_daily`` 会让历史日的这两轴
恒为 ``None``。两者来自**同一批 HTTP 响应**（``collect_market_snapshot``），不额外
增加请求。

成本：每个交易日 3 个股池 + 1 次全市场 + 「涨停池 ∩ 股池」逐股 ``lup/limit``
（约 57 次/日）。120 个交易日 ≈ 7000 次请求，串行约 25 分钟。

用法::

    MAIRUI_LICENCE=<证书> python Script/backfill_market_daily.py --days 120
    MAIRUI_LICENCE=<证书> python Script/backfill_market_daily.py --start 2025-06-01 --end 2026-12-11
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from ChanAnalyse.DataAPI.DuckStore import DuckStore  # noqa: E402
from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH  # noqa: E402
from ChanAnalyse.DataAPI.mairui_client import MairuiClient  # noqa: E402

log = logging.getLogger("backfill_market_daily")

LICENCE_ENV = "MAIRUI_LICENCE"
TABLE = "market_daily"
DETAIL_TABLE = "limit_pool_daily"


def trading_days(start: date, end: date) -> list[str]:
    """``[start, end]`` 内的交易日（``exchange_calendars`` XSHG，覆盖 2006–2026）。

    越界（2027 起）时抛 ``ValueError``——与 ``MairuiCalendar`` 的 fail-closed
    一致，不静默返回空列表把回补变成空跑。
    """
    import exchange_calendars as xcals

    cal = xcals.get_calendar("XSHG")
    sessions = cal.sessions_in_range(
        pd.Timestamp(start.isoformat()), pd.Timestamp(end.isoformat())
    )
    return [ts.strftime("%Y-%m-%d") for ts in sessions]


def backfill(
    days_list: list[str], *, db_path: str, client, codes=None,
    include_live_market: bool = False,
) -> dict:
    """逐交易日采集并批量落库（``market_daily`` + ``limit_pool_daily``）；返回统计。"""
    from Data.snapshot_market import collect_market_snapshot

    licence = getattr(client, "_licence", "") or os.environ.get(LICENCE_ENV, "")
    rows: list[dict] = []
    detail_rows: list[dict] = []
    failed: list[str] = []
    for index, day in enumerate(days_list, 1):
        try:
            row, details = collect_market_snapshot(
                client, day, codes=codes, licence=licence,
                include_live_market=include_live_market,
            )
        except Exception as e:  # noqa: BLE001 - 单日失败不中断整轮回补
            log.warning("[%d/%d] %s 采集失败：%s", index, len(days_list), day, e)
            failed.append(day)
            continue
        rows.append(row)
        detail_rows.extend(details or [])
        log.info(
            "[%d/%d] %s 涨停=%s 跌停=%s 炸板=%s 连板高度=%s 涨/跌/平=%s/%s/%s 明细=%d",
            index,
            len(days_list),
            day,
            row.get("limit_up_count"),
            row.get("limit_down_count"),
            row.get("broken_count"),
            row.get("max_streak"),
            row.get("up_count"),
            row.get("down_count"),
            row.get("flat_count"),
            len(details or []),
        )

    written = 0
    detail_written = 0
    if rows:
        with DuckStore(db_path) as store:
            store.ensure_tables()
            written = store.upsert(TABLE, pd.DataFrame(rows))
            if detail_rows:
                detail_written = store.upsert(DETAIL_TABLE, pd.DataFrame(detail_rows))
    return {
        "days": len(days_list),
        "rows": len(rows),
        "written": written,
        "detail_rows": len(detail_rows),
        "detail_written": detail_written,
        "failed": failed,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="回补 market_daily 历史")
    parser.add_argument("--days", type=int, default=120, help="回补最近 N 个交易日")
    parser.add_argument("--start", help="起始日期 YYYY-MM-DD（与 --end 配对）")
    parser.add_argument("--end", help="结束日期 YYYY-MM-DD（默认最近交易日）")
    parser.add_argument("--db-path", default=DEFAULT_DB_PATH)
    parser.add_argument("--codes-file", help="股池文件（每行一个代码）；缺省用涨停池全部")
    parser.add_argument(
        "--include-live-market",
        action="store_true",
        help="也取全市场涨跌家数/成交额（仅对最新交易日有效；1 次/分钟限流）",
    )
    parser.add_argument("--min-interval", type=float, default=0.05)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    licence = (os.environ.get(LICENCE_ENV) or "").strip()
    if not licence:
        log.error("未配置 %s，退出（exit 2）", LICENCE_ENV)
        return 2

    if args.start and args.end:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    else:
        end = date.fromisoformat(args.end) if args.end else date.today()
        # 按自然日倒推并多留 1.6 倍余量（周末/节假日）
        start = end - timedelta(days=int(args.days * 1.6) + 10)

    try:
        days_list = trading_days(start, end)
    except ValueError as e:
        log.error("交易日历越界：%s", e)
        return 2
    if not days_list:
        log.error("区间内没有交易日：%s ~ %s", start, end)
        return 1
    days_list = days_list[-args.days:] if not (args.start and args.end) else days_list

    codes = None
    if args.codes_file:
        codes = [
            line.strip()
            for line in Path(args.codes_file).read_text(encoding="utf-8-sig").splitlines()
            if line.strip()
        ]
        log.info("股池：%d 只（封成比只在这些股里取）", len(codes))

    log.info("回补 %d 个交易日：%s ~ %s", len(days_list), days_list[0], days_list[-1])
    client = MairuiClient(licence, min_interval=args.min_interval)
    stats = backfill(
        days_list,
        db_path=args.db_path,
        client=client,
        codes=codes,
        include_live_market=args.include_live_market,
    )
    log.info(
        "完成：%d 天，成功 %d，写入 market_daily %d 行 / limit_pool_daily %d 行，失败 %d 天%s",
        stats["days"],
        stats["rows"],
        stats["written"],
        stats["detail_written"],
        len(stats["failed"]),
        f"（{stats['failed']}）" if stats["failed"] else "",
    )
    return 1 if stats["failed"] and not stats["rows"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
