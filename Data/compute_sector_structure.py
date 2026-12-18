# -*- coding: utf-8 -*-
"""
板块缠论批算脚本（Phase 7 Task 7.6）：DuckDB 读板块 K 线 → CChan 计算 → PG 落
`sector_structure`。

口径：
    - 只算 **已落库** 的板块 K 线（`kline.code LIKE 'bk.%'`），不触网；
    - 一律 `autype='NONE'`（板块指数无复权），走
      `WebAPI/sector_chan_service` 的独立入口，不经过 `chan_service`；
    - 结果落独立 `sector_structure` 表，**不写 `bsp_index`**。

用法：
    # 指定板块（裸码即可；也接受 bk.BK0995 / 90.BK0995）
    python Data/compute_sector_structure.py --codes BK0995,BK0812 --kl-type K_DAY

    # 不指定 --codes 时，自动发现库里所有 bk.* 板块
    python Data/compute_sector_structure.py --kl-type K_DAY --limit 50

    # 只算不落库（诊断用）
    python Data/compute_sector_structure.py --codes BK0995 --dry-run

缠论计算不便宜：脚本串行执行并逐板块记录耗时，便于估算全量批算窗口。
PG 未配置/不可达时仍会计算并打印结果（失败开放），只是不落库。

退出码（供 cron / 运维感知整批状态）：
    0  正常：至少一个板块算出了结构（非 dry-run 时至少一个成功落库）
    1  有板块计算异常，或非 dry-run 时全部落库失败（PG 不可达？）
    2  没有任何板块可算：库里没有 ``bk.*`` / ``autype='NONE'`` 数据，或所有板块
       都无可用 K 线。此时**不是**「一切正常无事可做」，而是板块 K 线采集没有
       产出数据——旧实现返回 0，会让 cron 把「管道没数据」误判成成功。
"""

import argparse
import logging
import os
import sys
import time

# 允许直接运行本脚本（免 PYTHONPATH）：把项目根插入 sys.path
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ChanAnalyse.Common.CEnum import KL_TYPE  # noqa: E402
from ChanAnalyse.DataAPI.KLineStore import KLineStore, path_available  # noqa: E402
from WebAPI.config import PG_DSN  # noqa: E402
from WebAPI.sector_chan_service import (  # noqa: E402
    compute_and_persist_sector_structure,
    compute_sector_structure,
)

log = logging.getLogger("compute_sector_structure")

DEFAULT_DB_PATH = os.path.join(_ROOT, "Data", "kl_store.duckdb")


def _parse_codes(raw: str) -> list[str]:
    return [c.strip() for c in raw.split(",") if c.strip()]


def _resolve_kl_type(name: str) -> KL_TYPE:
    try:
        return KL_TYPE[name]
    except KeyError:
        raise SystemExit(f"未知 K 线级别: {name}")


def discover_sector_codes(db_path: str, kl_type: str) -> list[str]:
    """从 DuckDB 发现已落库的板块码（裸码，按 code 升序）。"""
    if not path_available(db_path):
        log.warning("DuckDB 文件不存在: %s", db_path)
        return []
    with KLineStore(db_path, read_only=True) as store:
        rows = store.execute(
            "SELECT DISTINCT code FROM kline "
            "WHERE code LIKE ? AND autype='NONE' AND kl_type=? ORDER BY code",
            ["bk.%", kl_type],
        )
    return [str(r[0])[len("bk."):] for r in rows if str(r[0]).startswith("bk.")]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="板块缠论批算（DuckDB 读 + PG 写）")
    parser.add_argument("--codes", help="逗号分隔的板块码，如 BK0995,BK0812；缺省时自动发现")
    parser.add_argument("--kl-type", default="K_DAY", help="K 线级别（默认 K_DAY）")
    parser.add_argument("--trade-date", help="结构快照交易日（默认取该板块最后一根 K 线日期）")
    parser.add_argument("--db-path", default=DEFAULT_DB_PATH, help=f"DuckDB 路径（默认 {DEFAULT_DB_PATH}）")
    parser.add_argument("--limit", type=int, help="本次最多计算的板块数")
    parser.add_argument("--dry-run", action="store_true", help="只计算不落 PG")
    parser.add_argument("--log-level", default="INFO", help="日志级别（默认 INFO）")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    lv = _resolve_kl_type(args.kl_type)
    if not PG_DSN and not args.dry_run:
        log.warning("PG_DSN 未配置：将只计算并打印，不落 sector_structure（失败开放）")

    codes = _parse_codes(args.codes) if args.codes else discover_sector_codes(
        args.db_path, lv.name
    )
    if args.limit is not None:
        codes = codes[: args.limit]
    if not codes:
        log.error(
            "没有可计算的板块（DuckDB 中无 bk.* / autype=NONE / %s 数据）"
            "——板块 K 线采集未产出数据，批算无事可做",
            lv.name,
        )
        return 2

    log.info("开始批算 %d 个板块，级别=%s，db=%s", len(codes), lv.name, args.db_path)
    computed = 0
    empty = 0
    failed = 0
    persisted = 0
    persist_failed = 0
    started = time.perf_counter()

    for code in codes:
        t0 = time.perf_counter()
        try:
            if args.dry_run:
                row = compute_sector_structure(
                    code, lv, args.trade_date, db_path=args.db_path
                )
            else:
                row = compute_and_persist_sector_structure(
                    code, lv, args.trade_date, db_path=args.db_path
                )
        except Exception:  # 单板块失败隔离：批算不因一个板块中断
            failed += 1
            log.exception("板块计算失败: %s", code)
            continue
        elapsed_ms = (time.perf_counter() - t0) * 1000

        if row is None:
            empty += 1
            log.info("%s 无可用 K 线（跳过），耗时 %.0f ms", code, elapsed_ms)
            continue

        computed += 1
        if not args.dry_run:
            if row.get("persisted"):
                persisted += 1
            else:
                persist_failed += 1
        log.info(
            "%s %s 完成：%.0f ms，klines=%s，bi=%s，zs=[%s, %s]，price=%s，"
            "bsp=%s/%s",
            code,
            lv.name,
            elapsed_ms,
            row["structure_json"].get("klines"),
            row["structure_json"].get("bi_count"),
            row["last_zs_low"],
            row["last_zs_high"],
            row["price"],
            row["bsp_types"],
            row["bsp_is_buy"],
        )

    total_s = time.perf_counter() - started
    log.info(
        "批算结束：computed=%d persisted=%d persist_failed=%d empty=%d failed=%d"
        " 总耗时 %.1fs%s",
        computed,
        persisted,
        persist_failed,
        empty,
        failed,
        total_s,
        "（dry-run，未落库）" if args.dry_run else "",
    )
    # 运维/ cron 需要从退出码感知整批失败：有板块计算异常或全部落库失败都算失败。
    if failed > 0:
        return 1
    if not args.dry_run and computed > 0 and persisted == 0:
        log.error("所有板块都未能落库（PG 不可达？）")
        return 1
    if computed == 0:
        log.error(
            "所有板块都无可用 K 线（%d 个全部跳过），未产出任何结构", len(codes)
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
