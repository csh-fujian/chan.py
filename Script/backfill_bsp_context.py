# -*- coding: utf-8 -*-
"""回填 ``bsp_index.context_score`` / ``context_json``（Phase 5 Task 5.5 支持脚本）。

Task 5.5 的取数接线完成后，存量 ``bsp_index`` 行仍是 NULL（``grade_score``
语义没变、``LADDER_SCHEMA_VERSION`` 未 bump，不会自动触发全量重算）。本脚本
按 code 分批调用同一套 ``_ContextData`` / ``_context_columns``，把已有的买卖点
补上上下文分，供 Task 5.6 守门分组统计。

- **只更新 context 两列**，不碰 ``grade_score`` / 三道边界；
- 三轴任一缺失 → 写 NULL（与在线链路一致，不写 0）；
- ``--dry-run`` 只输出统计，不写库；
- PG 不可用 → 打印说明并以退出码 0 结束（与其它只读/补数脚本一致）。

用法::

    PG_DSN=<dsn> PYTHONPATH=. .venv/Scripts/python.exe \\
        Script/backfill_bsp_context.py [--dry-run] [--limit N] [--batch 200]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

PG_DOWN_TEXT = "PG 不可用，无法回填 context_score"

_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def table_name(value: str) -> str:
    """校验表名（仅标识符），防止 --table 注入。"""
    name = str(value or "").strip()
    if not _TABLE_RE.match(name):
        raise ValueError(f"非法表名: {value!r}")
    return name


_UPDATE_SQL = """
UPDATE {table}
   SET context_score = %s,
       context_json  = %s::jsonb
 WHERE code = %s
   AND kl_type = %s
   AND autype = %s
   AND bsp_date = %s
   AND bsp_type = %s
   AND is_buy = %s
   AND time_key = %s
"""


def _connect():
    root = str(_REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)

    from WebAPI.config import PG_DSN

    if not PG_DSN:
        return None
    import psycopg2

    try:
        conn = psycopg2.connect(PG_DSN)
    except psycopg2.Error:
        return None
    # 取数后要跑一长串上下文查询；保持 idle-in-transaction 会持有
    # bsp_index 的 ACCESS SHARE 锁，挡住其它进程的惰性 ALTER（实测会死等）。
    conn.autocommit = True
    return conn


def fetch_rows(
    conn, limit: int = 0, table: str = "bsp_index"
) -> list[tuple]:
    """取需要回填的 bsp_index 行（按 code 排序，便于共享取数缓存）。"""
    sql = (
        "SELECT code, kl_type, autype, bsp_date, bsp_type, is_buy, time_key "
        f"  FROM {table_name(table)} "
        " ORDER BY code, kl_type, autype, bsp_date, bsp_type, time_key"
    )
    if limit and limit > 0:
        sql += " LIMIT %s"
    with conn.cursor() as cur:
        cur.execute(sql, (limit,) if limit and limit > 0 else None)
        rows = list(cur.fetchall())
    conn.commit()
    return rows


def build_updates(rows: list[tuple]) -> tuple[list[tuple], int]:
    """计算每行的 (context_score, context_json)；返回 (参数列表, 非空条数)。

    按 code 分组处理：个股缓存用过即释放，市场级数据由进程级
    ``_MarketSnapshot`` 共享，避免全量回填时把所有 code 的全市场数据同时留在
    内存里。
    """
    from WebAPI.incremental_engine import (
        _ContextData,
        _context_columns,
        _get_market_snapshot,
    )

    grouped: dict[str, list[tuple]] = {}
    for row in rows:
        grouped.setdefault(str(row[0]), []).append(row)

    market = _get_market_snapshot()
    updates: list[tuple] = []
    non_null = 0
    for code, group in grouped.items():
        dates = [str(row[3])[:10] for row in group]
        data = _ContextData(code, dates, market=market)
        for row in group:
            _, kl_type, autype, bsp_date, bsp_type, is_buy, time_key = row
            score, context = _context_columns(
                code, str(bsp_date)[:10], bool(is_buy), data=data
            )
            if score is not None:
                non_null += 1
            updates.append(
                (
                    score,
                    json.dumps(context, ensure_ascii=False),
                    code,
                    kl_type,
                    autype,
                    str(bsp_date)[:10],
                    bsp_type,
                    bool(is_buy),
                    time_key,
                )
            )
    return updates, non_null


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="回填 bsp_index 的 context_score/context_json（只写这两列）"
    )
    parser.add_argument("--limit", type=int, default=0, help="最多处理 N 行")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写库")
    parser.add_argument("--batch", type=int, default=200, help="每批提交行数")
    parser.add_argument(
        "--table",
        default="bsp_index",
        help="目标表（默认 bsp_index；验证时可指向 bsp_index_verify 副本）",
    )
    args = parser.parse_args(argv)

    conn = _connect()
    if conn is None:
        print(PG_DOWN_TEXT)
        return 0

    try:
        rows = fetch_rows(conn, args.limit, args.table)
        updates, non_null = build_updates(rows)
        print(
            f"待回填 {len(updates)} 行；context 非空 {non_null} 行"
            f"（{non_null / len(updates) * 100:.1f}%）"
            if updates
            else "bsp_index 无行"
        )
        if args.dry_run or not updates:
            return 0

        batch = max(1, int(args.batch or 200))
        with conn.cursor() as cur:
            for start in range(0, len(updates), batch):
                cur.executemany(
                    _UPDATE_SQL.format(table=table_name(args.table)),
                    updates[start:start + batch],
                )
                conn.commit()
                print(f"  已提交 {min(start + batch, len(updates))}/{len(updates)}")
    except Exception as exc:  # noqa: BLE001 - 补数脚本失败开放
        conn.rollback()
        print(f"回填失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
