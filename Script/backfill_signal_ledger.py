# -*- coding: utf-8 -*-
"""一次性静默回填 signal_event（BSP + 形态）。

全市场 BSP 补算后，bsp_index 约 495 万行、pattern_signal 约 533 万行；
标准 ``signals.sync.sync_once`` 会把这些全部读进内存，并在已有
``signal_sync_state`` 的情况下把它们当新信号派发通知——不可接受。

这里按代码分块流式读取，逐块调用 ``signal_store.upsert_many(..., backfilled=True)``：
- 不调用 dispatch_new_events，因此不会发送任何通知/预警；
- 新事件标记 backfilled=True（历史回填语义）；
- 每块只保留一个代码的 SignalRow，内存可控；
- 可重复执行（ON CONFLICT 幂等）。

用法（先 source Script/env.local.sh）：
    PYTHONPATH=. .venv/bin/python Script/backfill_signal_ledger.py
"""

from __future__ import annotations

import argparse
import logging
import time

import psycopg2

from WebAPI import pattern_store
from WebAPI.signals import adapters, signal_store
from WebAPI.stock_store import ST_EXCLUDE_SQL

log = logging.getLogger("backfill_signal_ledger")

_BSP_SQL = f"""
    SELECT b.code, b.kl_type, b.autype, b.bsp_date, b.bsp_type,
           b.is_buy, b.price, b.time_key,
           COALESCE(s.name, b.code) AS stock_name,
           b.is_sure, b.ladder,
           b.entry_point, b.entry_method, b.entry_level,
           b.grade_score, b.grade_qual,
           b.context_score, b.context_json
    FROM bsp_index b
    LEFT JOIN stock s ON b.code = s.code
    WHERE b.code = %s AND {ST_EXCLUDE_SQL}
    ORDER BY b.bsp_date DESC, b.kl_type, b.bsp_type, b.is_buy,
             b.time_key, b.autype
"""


def _bsp_items(conn, code: str) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(_BSP_SQL, (code,))
        rows = cur.fetchall()
    return [
        {
            "code": r[0],
            "kl_type": r[1],
            "autype": r[2],
            "bsp_date": r[3].isoformat() if hasattr(r[3], "isoformat") else str(r[3]),
            "bsp_type": r[4],
            "is_buy": r[5],
            "price": r[6],
            "time_key": r[7],
            "name": r[8],
            "is_sure": r[9],
            "ladder": r[10],
            "entry_point": r[11],
            "entry_method": r[12],
            "entry_level": r[13],
            "grade_score": r[14],
            "grade_qual": r[15],
            "context_score": r[16],
            "context_json": r[17],
        }
        for r in rows
    ]


def _all_codes(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT code FROM bsp_index "
            "UNION SELECT DISTINCT code FROM pattern_signal ORDER BY 1"
        )
        return [r[0] for r in cur.fetchall()]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="静默回填 signal_event")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个代码（调试）")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    import os

    dsn = os.environ.get("PG_DSN", "")
    if not dsn:
        parser.error("PG_DSN 未设置")
    conn = psycopg2.connect(dsn)
    # 读取用的 select 不保留事务；否则读锁会阻塞 bsp_store._ensure_tables 的
    # ALTER TABLE（同一脚本随后会通过另一连接触发），造成互等。
    conn.autocommit = True
    codes = _all_codes(conn)
    if args.limit > 0:
        codes = codes[: args.limit]
    log.info("signal backfill: %d codes", len(codes))
    started = time.time()
    total_added = 0
    total_updated = 0
    total_rows = 0
    failed: list[str] = []

    for i, code in enumerate(codes, 1):
        try:
            structure_cache: dict = {}
            bsp_items = _bsp_items(conn, code)
            bsp_rows = [adapters._bsp_row(item, structure_cache) for item in bsp_items]

            pat_items = pattern_store.get_patterns_by_code(code) or []
            pat_rows = [
                adapters._pattern_row(item)
                for item in pat_items
                if not item.get("invalid")
            ]
            rows = bsp_rows + pat_rows
            total_rows += len(rows)
            if rows:
                result = signal_store.upsert_many(rows, backfilled=True)
                total_added += len(result.get("added") or [])
                total_updated += int(result.get("updated") or 0)
        except Exception:  # noqa: BLE001 - 单代码失败不中断全量
            log.exception("backfill failed code=%s", code)
            failed.append(code)

        if i % 100 == 0 or i == len(codes):
            log.info(
                "signal backfill progress: code %d/%d rows=%d added=%d updated=%d failed=%d elapsed=%.0fs",
                i, len(codes), total_rows, total_added, total_updated,
                len(failed), time.time() - started,
            )

    with conn.cursor() as cur:
        cur.execute("UPDATE signal_sync_state SET backfilled_at = NOW()")
        cur.execute("ANALYZE signal_event")
    conn.commit()
    conn.close()
    log.info(
        "signal backfill done: codes=%d rows=%d added=%d updated=%d failed=%d elapsed=%.0fs",
        len(codes), total_rows, total_added, total_updated, len(failed),
        time.time() - started,
    )
    if failed:
        log.error("failed codes: %s", failed[:50])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
