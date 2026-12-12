# -*- coding: utf-8 -*-
"""存量分钟线复权口径迁移：``QFQ`` → ``NONE``。

背景
----
分钟级数据源（麦蕊）只有不复权口径，而存量库里的分钟线全部标成 ``QFQ``。
计算侧自本变更起按级别取口径（``CEnum.autype_for``：分钟级 ``NONE``、
日线及以上 ``QFQ``），若不迁移，存量分钟线在 ``NONE`` 口径下一条都读不到，
且 ``bsp_index`` 存量行与新行口径不一致。

用户已确认（2026-12-12）：分钟级统一不复权，不再需要前复权分钟数据。

本脚本做且只做一件事
--------------------
``UPDATE kline SET autype='NONE' WHERE kl_type IN (<分钟级>) AND autype='QFQ'``

- **幂等**：重复执行时第二次更新 0 行。
- **不可逆**（有损）：前复权分钟线被改标为不复权。没有回滚选项——
  用户已接受不复权口径；如需旧数据请从备份文件恢复。
- **不迁移**日线及以上（K_DAY/K_WEEK/K_MON…仍是 QFQ）。

使用
----
1. 先停掉后端与灌数进程（DuckDB 单文件只允许一个写进程）：
       # 停 FastAPI / Data/download_kl.py 等所有持有 Data/kl_store.duckdb 的进程
2. 备份库文件：
       cp Data/kl_store.duckdb Data/kl_store.duckdb.bak
3. 试跑（只读，打印将影响的行数）：
       .venv/Scripts/python.exe Script/migrate_minute_autype.py --dry-run
4. 正式执行（必须显式确认已备份）：
       .venv/Scripts/python.exe Script/migrate_minute_autype.py --yes-i-have-backup
5. 迁移后跑一次缠论计算并观察买卖点集合变化（不复权在除权日有价格跳空，
   可能多出假笔/假缺口）——记录即可，无需回滚。

默认操作主树 ``Data/kl_store.duckdb``（相对仓库根目录运行）；可用 ``--db`` 指定。
"""

from __future__ import annotations

import argparse
import os
import sys

# 分钟级（KL_TYPE 值 < K_DAY）。存量库实际只有 K_5M/K_15M/K_30M/K_60M，
# 其余级别列出只是让脚本对未来数据同样成立（匹配 0 行无副作用）。
MINUTE_KL_TYPES = (
    "K_1M",
    "K_3M",
    "K_5M",
    "K_10M",
    "K_15M",
    "K_30M",
    "K_60M",
)

DEFAULT_DB = "Data/kl_store.duckdb"

EXIT_OK = 0
EXIT_DB_MISSING = 2
EXIT_BACKUP_UNCONFIRMED = 3
EXIT_DB_ERROR = 4


def _connect(path: str, read_only: bool):
    import duckdb

    return duckdb.connect(path, read_only=read_only)


def _counts(conn) -> dict[str, int]:
    """分钟级行数按 autype 分组统计（迁移前后各看一次）。"""
    placeholders = ", ".join(["?"] * len(MINUTE_KL_TYPES))
    rows = conn.execute(
        f"""
        SELECT autype, COUNT(*) FROM kline
        WHERE kl_type IN ({placeholders})
        GROUP BY autype ORDER BY autype
        """,
        list(MINUTE_KL_TYPES),
    ).fetchall()
    return {str(autype): int(n) for autype, n in rows}


def _print_counts(title: str, counts: dict[str, int]) -> None:
    print(f"\n{title}")
    if not counts:
        print("  （无分钟级行）")
        return
    for autype, n in counts.items():
        print(f"  autype={autype:<6} {n:>10,} 行")


def _table_exists(conn) -> bool:
    rows = conn.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'kline'"
    ).fetchall()
    return bool(rows and rows[0][0])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="存量分钟线 autype QFQ → NONE 迁移（幂等、不可逆）"
    )
    parser.add_argument("--db", default=DEFAULT_DB, help=f"DuckDB 文件路径（默认 {DEFAULT_DB}）")
    parser.add_argument("--dry-run", action="store_true", help="只统计并打印，不写库")
    parser.add_argument(
        "--yes-i-have-backup",
        action="store_true",
        help="确认已备份库文件（正式执行必填）",
    )
    args = parser.parse_args(argv)

    db_path = args.db
    if not os.path.exists(db_path):
        print(f"[错误] 库文件不存在: {db_path}", file=sys.stderr)
        print("       请在主树（含 Data/kl_store.duckdb 的工作目录）运行，或用 --db 指定。",
              file=sys.stderr)
        return EXIT_DB_MISSING

    backup_cmd = f"cp {db_path} {db_path}.bak"
    print(f"库文件: {db_path}")
    print("迁移前请确认：")
    print("  1) 已停掉后端/灌数进程（DuckDB 单写者）")
    print(f"  2) 已备份: {backup_cmd}")

    if not args.dry_run and not args.yes_i_have_backup:
        print(
            "\n[中止] 正式执行需要显式确认已备份：加 --yes-i-have-backup；"
            "只想看影响面请用 --dry-run。",
            file=sys.stderr,
        )
        return EXIT_BACKUP_UNCONFIRMED

    try:
        conn = _connect(db_path, read_only=args.dry_run)
    except Exception as e:  # 最常见原因：仍有进程持锁
        print(f"[错误] 无法打开库（是否仍有进程持锁？）: {e}", file=sys.stderr)
        return EXIT_DB_ERROR

    try:
        if not _table_exists(conn):
            print("[错误] 库中没有 kline 表，无需迁移。", file=sys.stderr)
            return EXIT_DB_ERROR

        before = _counts(conn)
        _print_counts("迁移前（分钟级 autype 分布）", before)

        pending = before.get("QFQ", 0)
        if pending == 0:
            print("\n[完成] 没有 QFQ 的分钟级行，无需迁移（幂等）。")
            return EXIT_OK

        print(f"\n将把 {pending:,} 行分钟级 K 线从 QFQ 改标为 NONE。")

        if args.dry_run:
            print("[dry-run] 未写库。去掉 --dry-run 并加 --yes-i-have-backup 正式执行。")
            return EXIT_OK

        placeholders = ", ".join(["?"] * len(MINUTE_KL_TYPES))
        conn.execute("BEGIN TRANSACTION")
        try:
            conn.execute(
                f"""
                UPDATE kline SET autype = 'NONE'
                WHERE kl_type IN ({placeholders}) AND autype = 'QFQ'
                """,
                list(MINUTE_KL_TYPES),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        after = _counts(conn)
        _print_counts("迁移后（分钟级 autype 分布）", after)

        remaining = after.get("QFQ", 0)
        if remaining:
            print(f"\n[警告] 仍有 {remaining:,} 行 QFQ 分钟线，请检查。", file=sys.stderr)
            return EXIT_DB_ERROR
        print("\n[完成] 分钟级已全部为 NONE。下一步：跑一次缠论计算，记录买卖点集合变化。")
        return EXIT_OK
    except Exception as e:
        print(f"[错误] 迁移失败（事务已回滚）: {e}", file=sys.stderr)
        return EXIT_DB_ERROR
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
