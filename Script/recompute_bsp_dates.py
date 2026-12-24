# -*- coding: utf-8 -*-
"""
按指定日期区间窗口重算 bsp_index（不触碰其他历史日期行）。

用途示例：
    source Script/env.local.sh
    PYTHONPATH=. .venv/bin/python Script/recompute_bsp_dates.py \
        --date-from 2026-12-17 --date-to 2026-12-18 --workers 12
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import Any, Optional

import psycopg2

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ChanAnalyse.Chan import CChan  # noqa: E402
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE  # noqa: E402

from WebAPI import bsp_store, chan_config_store, incremental_engine  # noqa: E402
from WebAPI.chan_service import period_of_db_name, resolve_period, resolve_sub_level  # noqa: E402
from WebAPI.config import PG_DSN  # noqa: E402
from WebAPI.stock_store import ST_EXCLUDE_SQL  # noqa: E402

log = logging.getLogger("recompute_bsp_dates")

# 各周期 DuckDB 回看起点（覆盖充分笔/线段/中枢上下文同时控制单键耗时在数十毫秒）
_LOOKBACK_BEGIN: dict[str, str] = {
    "M": "2005-01-01",
    "W": "2016-01-01",
    "D": "2023-01-01",
    "60m": "2026-05-01",
    "30m": "2026-07-01",
    "15m": "2026-09-01",
    "5m": "2026-11-01",
}


def _compute_windowed_chan(code: str, kl_type: KL_TYPE, period: str, autype: str) -> Optional[CChan]:
    begin = _LOOKBACK_BEGIN.get(period, "2023-01-01")
    klus = incremental_engine._load_klus(code, kl_type, autype, begin=begin)
    if not klus:
        return None
    chan = CChan(
        code=code,
        data_src="custom:DuckDBAPI.CDuckDB",
        lv_list=[kl_type],
        config=incremental_engine._make_chan_config(),
        autype=AUTYPE[autype],
    )
    chan.trigger_load({kl_type: klus})
    return chan


def _process_code_group(
    args: tuple[str, list[tuple[str, str]], str, str],
) -> dict[str, Any]:
    code, keys, date_from, date_to = args
    # 子进程显式刷新配置缓存，确保读到最新 PG chan_config
    chan_config_store.invalidate_cache()

    sub_cache: dict[tuple[str, str], Optional[tuple[Any, Any, Any]]] = {}
    before_total = 0
    after_total = 0
    by_period_before: dict[str, int] = defaultdict(int)
    by_period_after: dict[str, int] = defaultdict(int)
    vetoed_count = 0
    failed: list[dict[str, str]] = []

    def _get_sub_result(kl_type: KL_TYPE) -> Optional[tuple[Any, Any, Any]]:
        sub_kl_type = resolve_sub_level(kl_type)
        if sub_kl_type is None:
            return None
        sub_period = period_of_db_name(sub_kl_type.name)
        if not sub_period:
            return None
        sub_autype = AUTYPE.NONE.name if sub_kl_type.value < KL_TYPE.K_DAY.value else AUTYPE.QFQ.name
        ck = (sub_period, sub_autype)
        if ck in sub_cache:
            return sub_cache[ck]
        try:
            sub_chan = _compute_windowed_chan(code, sub_kl_type, sub_period, sub_autype)
            if sub_chan is None:
                sub_cache[ck] = None
                return None
            sub_kl = sub_chan[sub_kl_type]
            sub_lst = sub_kl.bs_point_lst
            sub_bsps = list(sub_lst.getSortedBspList())
            sub_cache[ck] = (sub_bsps, sub_lst, sub_kl)
            return sub_cache[ck]
        except Exception:
            sub_cache[ck] = None
            return None

    # 缓存本代码已计算好的 (period, autype) -> chan，若恰好作为父级别子级则直接复用
    computed_chans: dict[tuple[str, str], CChan] = {}

    # 依赖序：小级别先算，大级别后算
    order = {"5m": 10, "15m": 15, "30m": 20, "60m": 30, "D": 40, "W": 50, "M": 60}
    sorted_keys = sorted(keys, key=lambda pair: (order.get(pair[0], 99), pair[1]))

    conn = psycopg2.connect(PG_DSN)
    try:
        for period, autype in sorted_keys:
            try:
                canonical, kl_type, _ = resolve_period(period)
                chan = _compute_windowed_chan(code, kl_type, canonical, autype)
                if chan is None:
                    continue
                computed_chans[(canonical, autype)] = chan
                # 若子级别刚算过，直接复用缓存
                sub_kl_type = resolve_sub_level(kl_type)
                sub_result = None
                if sub_kl_type is not None:
                    sub_period = period_of_db_name(sub_kl_type.name)
                    sub_autype = AUTYPE.NONE.name if sub_kl_type.value < KL_TYPE.K_DAY.value else AUTYPE.QFQ.name
                    if (sub_period, sub_autype) in computed_chans:
                        s_kl = computed_chans[(sub_period, sub_autype)][sub_kl_type]
                        s_lst = s_kl.bs_point_lst
                        sub_result = (list(s_lst.getSortedBspList()), s_lst, s_kl)
                    else:
                        sub_result = _get_sub_result(kl_type)

                all_rows = incremental_engine._extract_bsp_rows(
                    chan, kl_type, sub_result=sub_result, code=code
                )
                target_rows = [r for r in all_rows if date_from <= r[0] <= date_to]
                # 统计被封板否决的特征行（未确认、无 ·介、分数<=25）
                vetoed_count += sum(
                    1 for r in target_rows if (not r[5]) and (not r[7]) and (r[10] is not None and r[10] <= 25)
                )

                with conn.cursor() as cur:
                    cur.execute(
                        """
                        DELETE FROM bsp_index
                        WHERE code = %s AND kl_type = %s AND autype = %s
                          AND bsp_date >= %s AND bsp_date <= %s
                        """,
                        (code, canonical, autype, date_from, date_to),
                    )
                    deleted = cur.rowcount
                    inserted = bsp_store._insert_bsp_rows(cur, code, canonical, autype, target_rows)
                conn.commit()
                before_total += deleted
                after_total += inserted
                by_period_before[canonical] += deleted
                by_period_after[canonical] += inserted
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                log.exception("重算失败 code=%s period=%s autype=%s", code, period, autype)
                failed.append({"code": code, "period": period, "autype": autype, "error": str(exc)})
    finally:
        conn.close()

    return {
        "code": code,
        "before": before_total,
        "after": after_total,
        "by_period_before": dict(by_period_before),
        "by_period_after": dict(by_period_after),
        "vetoed": vetoed_count,
        "failed": failed,
    }


def _fetch_target_keys(
    date_from: str,
    date_to: str,
    codes: Optional[list[str]] = None,
    periods: Optional[list[str]] = None,
) -> list[tuple[str, str, str]]:
    conds = [
        "b.bsp_date >= %s",
        "b.bsp_date <= %s",
        ST_EXCLUDE_SQL,
    ]
    params: list[Any] = [date_from, date_to]
    if codes:
        ph = ", ".join(["%s"] * len(codes))
        conds.append(f"b.code IN ({ph})")
        params.extend(codes)
    if periods:
        ph = ", ".join(["%s"] * len(periods))
        conds.append(f"b.kl_type IN ({ph})")
        params.extend(periods)

    conn = psycopg2.connect(PG_DSN)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT DISTINCT b.code, b.kl_type, b.autype
                FROM bsp_index b
                LEFT JOIN stock s ON b.code = s.code
                WHERE {' AND '.join(conds)}
                ORDER BY b.code, b.kl_type, b.autype
                """,
                params,
            )
            return [(r[0], r[1], r[2]) for r in cur.fetchall()]
    finally:
        conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="按日期区间窗口重算 bsp_index")
    parser.add_argument("--date-from", required=True, help="YYYY-MM-DD")
    parser.add_argument("--date-to", required=True, help="YYYY-MM-DD")
    parser.add_argument("--workers", type=int, default=8, help="并发进程数（默认 8）")
    parser.add_argument("--codes", default="", help="逗号分隔股票代码（可选）")
    parser.add_argument("--periods", default="", help="逗号分隔周期（可选，如 D,30m,60m）")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if not PG_DSN:
        raise RuntimeError("PG_DSN 未配置")

    codes = [c.strip() for c in args.codes.split(",") if c.strip()] or None
    periods = [p.strip() for p in args.periods.split(",") if p.strip()] or None

    t0 = time.time()
    keys = _fetch_target_keys(args.date_from, args.date_to, codes=codes, periods=periods)
    grouped: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for code, period, autype in keys:
        grouped[code].append((period, autype))
    tasks = [(code, grouped[code], args.date_from, args.date_to) for code in sorted(grouped)]

    log.info(
        "日期区间重算开始: %s ~ %s | keys=%d | codes=%d | workers=%d",
        args.date_from, args.date_to, len(keys), len(tasks), args.workers,
    )
    if not tasks:
        print("没有需要重算的键。")
        return 0

    total_before = 0
    total_after = 0
    total_vetoed = 0
    period_before: Counter[str] = Counter()
    period_after: Counter[str] = Counter()
    failed: list[dict[str, str]] = []
    done = 0

    if args.workers <= 1:
        for task in tasks:
            r = _process_code_group(task)
            total_before += r["before"]
            total_after += r["after"]
            total_vetoed += r["vetoed"]
            period_before.update(r["by_period_before"])
            period_after.update(r["by_period_after"])
            failed.extend(r["failed"])
            done += 1
            if done % 250 == 0 or done == len(tasks):
                log.info(
                    "进度: %d/%d 代码 | before=%d after=%d failed=%d elapsed=%.0fs",
                    done, len(tasks), total_before, total_after, len(failed), time.time() - t0,
                )
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(_process_code_group, task) for task in tasks]
            for fut in as_completed(futs):
                r = fut.result()
                total_before += r["before"]
                total_after += r["after"]
                total_vetoed += r["vetoed"]
                period_before.update(r["by_period_before"])
                period_after.update(r["by_period_after"])
                failed.extend(r["failed"])
                done += 1
                if done % 250 == 0 or done == len(tasks):
                    log.info(
                        "进度: %d/%d 代码 | before=%d after=%d failed=%d elapsed=%.0fs",
                        done, len(tasks), total_before, total_after, len(failed), time.time() - t0,
                    )

    print(
        f"\n重算完成 ({args.date_from} ~ {args.date_to}): "
        f"keys={len(keys)}, codes={len(tasks)}, "
        f"before={total_before}, after={total_after}, "
        f"removed={total_before - total_after}, low_score_unconfirmed={total_vetoed}, "
        f"failed={len(failed)}, elapsed={time.time() - t0:.1f}s"
    )
    print("按周期对比:")
    for p in sorted(set(period_before.keys()) | set(period_after.keys())):
        b = period_before[p]
        a = period_after[p]
        print(f"  {p:>3s}: {b} -> {a} (净变化 {a - b:+d})")
    if failed:
        print("失败明细（最多前 10 条）:")
        for item in failed[:10]:
            print(" ", item)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
