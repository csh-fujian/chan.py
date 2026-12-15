# -*- coding: utf-8 -*-
"""全市场 BSP 并行补算入口。

同一代码的多个级别有子级别依赖：
    5m → 30m/60m，30m → D，D → W，W → M
因此这里以 **code 为任务单位**：一个进程依次处理该代码的全部级别，
不同代码之间并行。这样既复用子级别快照（避免重复全量计算），又保证
同一代码不会有两个进程同时写 bsp_index/chan_snapshot/pattern_signal。

用法：
    PYTHONPATH=. .venv/bin/python -m WebAPI.full_catch_up \
        --workers 12 --force

`--force` 表示列出 DuckDB 中全部键（而不是只列水位落后的键）；每个键
仍然沿用 recompute_stock 的快照续算/配置指纹校验逻辑，不会丢失增量能力。
"""

from __future__ import annotations

import argparse
import logging
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed

from .incremental_engine import list_stale_keys, recompute_stock

log = logging.getLogger("full_catch_up")

#: 子级别依赖顺序：5m 先于 30m/60m，30m 先于 D，D 先于 W，W 先于 M。
_PERIOD_ORDER = {
    "5m": 10,
    "15m": 15,
    "30m": 20,
    "60m": 30,
    "D": 40,
    "W": 50,
    "M": 60,
}
_AUTYPE_ORDER = {"NONE": 0, "QFQ": 1, "HFQ": 2}


def _key_sort_key(key: tuple[str, str]) -> tuple[int, int, str]:
    period, autype = key
    return (_PERIOD_ORDER.get(period, 999), _AUTYPE_ORDER.get(autype, 99), autype)


def group_keys(keys: list[tuple[str, str, str]]) -> list[tuple[str, list[tuple[str, str]]]]:
    """把 ``(code, period, autype)`` 键按代码分组并排成依赖顺序。"""
    grouped: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for code, period, autype in keys:
        grouped[code].append((period, autype))
    tasks = []
    for code in sorted(grouped):
        tasks.append((code, sorted(grouped[code], key=_key_sort_key)))
    return tasks


def _process_code(
    task: tuple[str, list[tuple[str, str]]], force_full: bool = False
) -> dict:
    code, keys = task
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(process)d %(name)s %(levelname)s %(message)s",
        )
    updated = 0
    bsp_rows = 0
    failed = []
    for period, autype in keys:
        try:
            summary = recompute_stock(
                code, period, autype=autype, force_full=force_full
            )
        except Exception as e:  # noqa: BLE001 - 单键失败不影响同代码其他级别
            log.exception("补算失败：%s %s %s", code, period, autype)
            failed.append({
                "code": code,
                "kl_type": period,
                "autype": autype,
                "error": str(e),
            })
            continue
        if summary is not None:
            updated += 1
            bsp_rows += int(summary.get("bsp_rows") or 0)
    return {
        "code": code,
        "updated": updated,
        "bsp_rows": bsp_rows,
        "failed": failed,
    }


def run_parallel(
    workers: int,
    force: bool = True,
    codes=None,
    periods=None,
    force_full: bool = False,
) -> dict:
    """按代码并行补算；返回汇总结果。"""
    started = time.time()
    keys = list_stale_keys(codes=codes, periods=periods, force=force)
    tasks = group_keys(keys)
    log.info(
        "full catch-up: %d 个 key，%d 个代码，workers=%d，force=%s，force_full=%s",
        len(keys), len(tasks), workers, force, force_full,
    )
    total_updated = 0
    total_bsp_rows = 0
    failed: list[dict] = []
    done = 0

    if workers <= 1:
        for task in tasks:
            result = _process_code(task, force_full)
            total_updated += result["updated"]
            total_bsp_rows += result["bsp_rows"]
            failed.extend(result["failed"])
            done += 1
            if done % 25 == 0 or done == len(tasks):
                log.info(
                    "完整补算进度：代码 %d/%d，已更新键 %d，失败 %d，耗时 %.0fs",
                    done, len(tasks), total_updated, len(failed), time.time() - started,
                )
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(_process_code, task, force_full): task[0]
                for task in tasks
            }
            for future in as_completed(future_map):
                code = future_map[future]
                try:
                    result = future.result()
                except Exception as e:  # noqa: BLE001 - 子进程本身异常
                    log.exception("补算进程异常：%s", code)
                    failed.append({"code": code, "error": str(e)})
                    result = None
                if result is not None:
                    total_updated += result["updated"]
                    total_bsp_rows += result["bsp_rows"]
                    failed.extend(result["failed"])
                done += 1
                if done % 25 == 0 or done == len(tasks):
                    log.info(
                        "完整补算进度：代码 %d/%d，已更新键 %d，失败 %d，耗时 %.0fs",
                        done, len(tasks), total_updated, len(failed), time.time() - started,
                    )

    return {
        "scanned": len(keys),
        "codes": len(tasks),
        "updated": total_updated,
        "bsp_rows": total_bsp_rows,
        "failed": failed,
        "elapsed": time.time() - started,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="全市场 BSP 并行补算")
    parser.add_argument("--workers", type=int, default=8, help="并行进程数（默认 8）")
    parser.add_argument("--codes", default="", help="逗号分隔股票代码（默认全部）")
    parser.add_argument("--periods", default="", help="逗号分隔周期（默认全部）")
    parser.add_argument(
        "--force", action="store_true",
        help="列出全部 DuckDB 键（不只看水位落后的键）；仍保留快照续算",
    )
    parser.add_argument(
        "--force-full", action="store_true",
        help="忽略已有快照/游标，按当前 K 线从零全量重算（数据清洗后必须使用）",
    )
    args = parser.parse_args(argv)

    if args.workers <= 0:
        parser.error("--workers 必须大于 0")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    codes = [c.strip() for c in args.codes.split(",") if c.strip()] or None
    periods = [s.strip() for s in args.periods.split(",") if s.strip()] or None
    result = run_parallel(
        workers=args.workers,
        force=args.force,
        codes=codes,
        periods=periods,
        force_full=args.force_full,
    )
    print(
        f"scanned={result['scanned']} codes={result['codes']} "
        f"updated={result['updated']} failed={len(result['failed'])} "
        f"elapsed={result['elapsed']:.0f}s"
    )
    for failure in result["failed"]:
        print(f"  FAILED {failure}")
    return 0 if not result["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
