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
把分钟级 ``QFQ`` 行改标为 ``NONE``（日线及以上、其它复权口径不动）。

为什么不用 UPDATE
------------------
本机 5.1 亿分钟行、55GB DuckDB 的实测：
- 单条全表 UPDATE 在默认 19.1GB 内存下 OOM；
- 按时间或代码分批的 UPDATE 仍很慢（8M 行约 3.4 分钟，全表预计 >5 小时），
  且按时间切批仍会扫过全部 row group，同样 OOM；
- 在已有 5 亿行的表上 ``ALTER TABLE ADD PRIMARY KEY`` 也需要超大内存。

因此采用**新建库文件重建表**：
1. 新建 ``<db>.migrating`` 空库；
2. 创建与旧表同结构的空 ``kline``，在**空表**上建主键与二级时间索引；
3. 按代码范围分批 ``INSERT`` 旧表数据（索引随批量插入增量维护，
   每批内存有界）；
4. 校验行数/分钟 autype 分布/主键/索引后，``os.replace`` 原子替换旧库文件。

旧库在整个构建期间不被改写；任何一步失败只删除新文件。目标库当前必须
只有 ``kline`` 一张表（本项目的 ``Data/kl_store.duckdb`` 即如此），否则脚本
会拒绝执行，避免漏掉其它表。

注意：迁移会替换 ``Data/kl_store.duckdb`` 文件（inode 会变化）。运行前请停掉
所有打开该库的进程；如果其它工作树通过硬链接共享这个文件，它们不会自动更新。

使用
----
1. 先停掉后端与灌数进程（DuckDB 单文件只允许一个写进程）。
2. 备份库文件（macOS APFS 可用 ``cp -c`` 克隆得到瞬时一致副本）：
       cp -c Data/kl_store.duckdb Data/kl_store.duckdb.bak
3. 试跑（只读，打印将影响的行数）：
       .venv/bin/python Script/migrate_minute_autype.py --dry-run
4. 正式执行（必须显式确认已备份）：
       .venv/bin/python Script/migrate_minute_autype.py --yes-i-have-backup
       # 可按本机内存调整 DuckDB 会话：
       .venv/bin/python Script/migrate_minute_autype.py --yes-i-have-backup \
           --threads 8 --memory-limit 18GB --batch-codes 64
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
_MINUTE_KL_SQL = ", ".join(f"'{name}'" for name in MINUTE_KL_TYPES)

DEFAULT_DB = "Data/kl_store.duckdb"
DEFAULT_THREADS = 8
DEFAULT_MEMORY_LIMIT = "18GB"
DEFAULT_BATCH_CODES = 64
STAGING_SUFFIX = ".migrating"
INDEX_NAME = "idx_kline_type_autype_time"

EXIT_OK = 0
EXIT_DB_MISSING = 2
EXIT_BACKUP_UNCONFIRMED = 3
EXIT_DB_ERROR = 4


def _connect(path: str, read_only: bool):
    import duckdb

    return duckdb.connect(path, read_only=read_only)


def _table_exists(conn, table: str = "kline") -> bool:
    rows = conn.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?",
        [table],
    ).fetchall()
    return bool(rows and rows[0][0])


def _counts(conn, table: str = "kline") -> dict[str, int]:
    """分钟级行数按 autype 分组统计（迁移前后、新库校验都使用）。"""
    rows = conn.execute(
        f"""
        SELECT autype, COUNT(*) FROM {table}
        WHERE kl_type IN ({_MINUTE_KL_SQL})
        GROUP BY autype ORDER BY autype
        """
    ).fetchall()
    return {str(autype): int(n) for autype, n in rows}


def _total_rows(conn, table: str = "kline") -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _print_counts(title: str, counts: dict[str, int]) -> None:
    print(f"\n{title}")
    if not counts:
        print("  （无分钟级行）")
        return
    for autype, n in counts.items():
        print(f"  autype={autype:<6} {n:>10,} 行")


def _apply_memory_settings(conn, threads: int, memory_limit: str) -> None:
    """限制重建/索引构建的内存峰值。"""
    conn.execute("SET preserve_insertion_order = false")
    conn.execute(f"SET threads = {int(threads)}")
    safe_limit = str(memory_limit).replace("'", "''")
    conn.execute(f"SET memory_limit = '{safe_limit}'")


def _backup_is_valid(db_path: str) -> bool:
    """只读打开 ``<db>.bak`` 并查询一次，挡住损坏的热拷贝。"""
    backup = f"{db_path}.bak"
    if not os.path.exists(backup):
        print(f"[提示] 未找到备份文件 {backup}；按 --yes-i-have-backup 继续。")
        return True
    try:
        conn = _connect(backup, read_only=True)
    except Exception as e:  # noqa: BLE001
        print(f"[错误] 备份文件无法打开：{backup}：{e}", file=sys.stderr)
        return False
    try:
        if not _table_exists(conn):
            print(f"[错误] 备份文件里没有 kline 表：{backup}", file=sys.stderr)
            return False
        _total_rows(conn)  # 真正读一次，损坏的 DuckDB 文件会在这里报错
        print(f"[检查] 备份可读：{backup}")
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[错误] 备份文件不可读/已损坏：{backup}：{e}", file=sys.stderr)
        return False
    finally:
        conn.close()


def _expected_counts(before: dict[str, int]) -> dict[str, int]:
    expected = dict(before)
    qfq = expected.pop("QFQ", 0)
    if qfq:
        expected["NONE"] = expected.get("NONE", 0) + qfq
    return expected


def _select_list(conn, table: str = "kline") -> str:
    """按现有表结构生成 SELECT 列清单；只替换 autype 表达式，保留未来新增列。"""
    columns = [str(row[1]) for row in conn.execute(f"PRAGMA table_info('{table}')").fetchall()]
    exprs = []
    for column in columns:
        if column == "autype":
            exprs.append(
                "CASE WHEN kl_type IN "
                f"({_MINUTE_KL_SQL}) AND autype = 'QFQ' "
                "THEN 'NONE' ELSE autype END AS autype"
            )
        else:
            exprs.append(f'"{column}"')
    return ", ".join(exprs)


def _all_codes(conn) -> list[str]:
    rows = conn.execute("SELECT DISTINCT code FROM kline ORDER BY code").fetchall()
    return [str(row[0]) for row in rows]


def _code_batches(codes: list[str], batch_codes: int):
    """把有序代码切成互不重叠的半开区间 [start, end)；最后一批 end=None。"""
    for idx in range(0, len(codes), batch_codes):
        start = codes[idx]
        end = codes[idx + batch_codes] if idx + batch_codes < len(codes) else None
        yield start, end


def _remove_staging(path: str) -> None:
    for candidate in (path, f"{path}.wal"):
        if os.path.exists(candidate):
            os.remove(candidate)


def _check_single_table(conn) -> list[str]:
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema NOT IN ('information_schema', 'pg_catalog')"
    ).fetchall()
    return sorted(str(row[0]) for row in rows)


def _verify_new_db(path: str, expected: dict[str, int], expected_total: int) -> None:
    """重新打开新文件校验；不通过则抛异常，调用方不会替换旧库。"""
    conn = _connect(path, read_only=True)
    try:
        actual = _counts(conn)
        total = _total_rows(conn)
        if actual != expected or total != expected_total:
            raise RuntimeError(
                f"新库校验失败：分钟级分布 {actual}（期望 {expected}），"
                f"总行数 {total:,}（期望 {expected_total:,}）"
            )
        index_count = conn.execute(
            "SELECT COUNT(*) FROM duckdb_indexes() "
            "WHERE table_name = 'kline' AND index_name = ?",
            [INDEX_NAME],
        ).fetchone()[0]
        pk_count = conn.execute(
            "SELECT COUNT(*) FROM duckdb_constraints() "
            "WHERE table_name = 'kline' AND constraint_type = 'PRIMARY KEY'"
        ).fetchone()[0]
        if index_count != 1:
            raise RuntimeError(f"新库二级索引数量异常：{index_count}")
        if pk_count != 1:
            raise RuntimeError(f"新库主键数量异常：{pk_count}")
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="存量分钟线 autype QFQ → NONE 迁移（重建库文件、幂等、不可逆）"
    )
    parser.add_argument("--db", default=DEFAULT_DB, help=f"DuckDB 文件路径（默认 {DEFAULT_DB}）")
    parser.add_argument("--dry-run", action="store_true", help="只统计并打印，不写库")
    parser.add_argument(
        "--yes-i-have-backup",
        action="store_true",
        help="确认已备份库文件（正式执行必填；若 db.bak 存在会校验其可读）",
    )
    parser.add_argument(
        "--threads",
        type=int,
        default=DEFAULT_THREADS,
        help="DuckDB 线程数（默认 %d；OOM 时调小）" % DEFAULT_THREADS,
    )
    parser.add_argument(
        "--memory-limit",
        default=DEFAULT_MEMORY_LIMIT,
        help="DuckDB 会话内存上限（默认 %s；按本机内存调整）" % DEFAULT_MEMORY_LIMIT,
    )
    parser.add_argument(
        "--batch-codes",
        type=int,
        default=DEFAULT_BATCH_CODES,
        help="每批 INSERT 的代码数（默认 %d；越小越省内存、批次数越多）"
             % DEFAULT_BATCH_CODES,
    )
    args = parser.parse_args(argv)

    if args.threads <= 0:
        parser.error("--threads 必须大于 0")
    if not str(args.memory_limit).strip():
        parser.error("--memory-limit 不能为空")
    if args.batch_codes <= 0:
        parser.error("--batch-codes 必须大于 0")

    db_path = args.db
    if not os.path.exists(db_path):
        print(f"[错误] 库文件不存在: {db_path}", file=sys.stderr)
        print("       请在主树（含 Data/kl_store.duckdb 的工作目录）运行，或用 --db 指定。",
              file=sys.stderr)
        return EXIT_DB_MISSING
    if os.path.exists(f"{db_path}.wal"):
        print(
            f"[错误] 检测到未清理的 WAL 文件：{db_path}.wal。\n"
            "       请先正常打开并关闭一次旧库完成 checkpoint，或确认没有写入进程后再试。",
            file=sys.stderr,
        )
        return EXIT_DB_ERROR

    backup_cmd = f"cp -c {db_path} {db_path}.bak"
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
    if not args.dry_run and not _backup_is_valid(db_path):
        return EXIT_BACKUP_UNCONFIRMED

    old_conn = None
    new_conn = None
    staging_path = f"{db_path}{STAGING_SUFFIX}"
    try:
        try:
            old_conn = _connect(db_path, read_only=True)
        except Exception as e:  # 最常见原因：仍有进程持锁
            print(f"[错误] 无法打开库（是否仍有进程持锁？）: {e}", file=sys.stderr)
            return EXIT_DB_ERROR

        tables = _check_single_table(old_conn)
        if "kline" not in tables:
            print("[错误] 库中没有 kline 表，无需迁移。", file=sys.stderr)
            return EXIT_DB_ERROR
        extra_tables = [t for t in tables if t != "kline"]
        if extra_tables:
            print(
                "[错误] 该库除 kline 外还有表，本脚本只迁移 kline，不能覆盖整个库文件："
                f"{', '.join(extra_tables)}",
                file=sys.stderr,
            )
            return EXIT_DB_ERROR

        before = _counts(old_conn)
        before_total = _total_rows(old_conn)
        _print_counts("迁移前（分钟级 autype 分布）", before)
        pending = before.get("QFQ", 0)

        if pending == 0:
            print("\n[完成] 没有 QFQ 的分钟级行，无需迁移（幂等）。")
            return EXIT_OK

        print(f"\n将把 {pending:,} 行分钟级 K 线从 QFQ 改标为 NONE。")
        codes = _all_codes(old_conn)
        batches = list(_code_batches(codes, args.batch_codes))
        print(
            f"按代码分 {len(batches)} 批重建新库（每批 {args.batch_codes} 个代码）；"
            "旧库在构建完成前不会被修改。"
        )

        if args.dry_run:
            print("[dry-run] 未写库。去掉 --dry-run 并加 --yes-i-have-backup 正式执行。")
            return EXIT_OK

        _remove_staging(staging_path)
        try:
            new_conn = _connect(staging_path, read_only=False)
            _apply_memory_settings(new_conn, args.threads, args.memory_limit)
            escaped_db = db_path.replace("'", "''")
            new_conn.execute(f"ATTACH '{escaped_db}' AS src (READ_ONLY)")
            new_conn.execute("CREATE TABLE kline AS SELECT * FROM src.kline LIMIT 0")
            new_conn.execute(
                "ALTER TABLE kline ADD PRIMARY KEY (code, kl_type, autype, time_key)"
            )
            new_conn.execute(
                f"CREATE INDEX {INDEX_NAME} ON kline(kl_type, autype, time_key)"
            )
            print(
                f"DuckDB 会话设置：threads={args.threads}，"
                f"memory_limit={args.memory_limit}，preserve_insertion_order=false"
            )
            print(f"新库：{staging_path}")

            select_list = _select_list(old_conn)
            for idx, (start_code, end_code) in enumerate(batches, 1):
                sql = (
                    f"INSERT INTO kline SELECT {select_list} FROM src.kline "
                    "WHERE code >= ?"
                )
                params = [start_code]
                if end_code is not None:
                    sql += " AND code < ?"
                    params.append(end_code)
                inserted = int(new_conn.execute(sql, params).fetchone()[0])
                range_text = (
                    f"[{start_code}, {end_code})"
                    if end_code is not None
                    else f">= {start_code}"
                )
                print(
                    f"[{idx}/{len(batches)}] code {range_text}：{inserted:,} 行"
                )

            new_conn.execute("CHECKPOINT")
            new_conn.close()
            new_conn = None
            if os.path.exists(f"{staging_path}.wal"):
                raise RuntimeError(
                    f"新库关闭后仍残留 WAL 文件：{staging_path}.wal"
                )
            _verify_new_db(staging_path, _expected_counts(before), before_total)

            old_conn.close()
            old_conn = None
            if os.path.exists(f"{db_path}.wal"):
                raise RuntimeError(f"旧库在迁移期间出现了 WAL 文件：{db_path}.wal")

            try:
                os.chmod(staging_path, os.stat(db_path).st_mode & 0o777)
            except OSError:
                pass
            os.replace(staging_path, db_path)
        except Exception as e:  # noqa: BLE001
            if new_conn is not None:
                try:
                    new_conn.close()
                except Exception:
                    pass
                new_conn = None
            _remove_staging(staging_path)
            print(
                f"\n[错误] 重建迁移失败，旧库未替换（可重跑）：{e}",
                file=sys.stderr,
            )
            return EXIT_DB_ERROR

        print(
            f"\n[完成] 新库已替换 {db_path}；分钟级已全部为 NONE"
            f"（本次改标 {pending:,} 行）。下一步：跑一次缠论计算并记录买卖点集合变化。"
        )
        return EXIT_OK
    except Exception as e:
        print(f"[错误] 迁移失败: {e}", file=sys.stderr)
        return EXIT_DB_ERROR
    finally:
        for conn in (new_conn, old_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


if __name__ == "__main__":
    sys.exit(main())
