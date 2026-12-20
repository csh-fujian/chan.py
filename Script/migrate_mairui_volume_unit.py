# -*- coding: utf-8 -*-
"""存量麦蕊 K 线成交量单位迁移：``手`` → ``股``（``volume = volume * 100.0``）。

背景
----
存量 ``Data/kl_store.duckdb`` 中，旧 BaoStock 历史数据（``source IS NULL``）
的 ``volume`` 单位是「股」，而麦蕊（``source = 'mairui'``，含个股与 9 只指数）
的原始 ``v`` 字段单位是「手（100 股）」，历史入库时未乘 100，导致跨源切换点
（2026-09-24）前后的成交量相差 100 倍。

配合 ``MairuiAPI._create_item_dict`` 的修复，本脚本将存量 ``source = 'mairui'``
行的 ``volume`` 统一乘以 ``100.0`` 归一为「股」。

安全与幂等
----------
1. 不直接改写原库：先用 ``cp -c``（macOS APFS CoW 克隆，不支持时回退
   ``shutil.copy2``）生成 ``<db>.migrating`` 副本，在副本上按 ``code`` 分批
   ``UPDATE``，校验通过后再 ``os.replace`` 原子替换。
2. 幂等守卫：通过 ``MEDIAN(turnover / (volume * close))``（个股，优先 K_DAY）
   和 ``MEDIAN(turnover / volume)``（指数，优先 K_DAY）判断是否已迁移：
   - 已迁移态（个股 < 10 且无指数或指数 < 200）→ 打印提示并直接返回 0；
   - 混合/中间异常态 → 报错中止，绝不盲目再乘 100。
3. 正式执行必须传 ``--yes-i-have-backup``；若 ``<db>.bak`` 存在会先校验可读。

使用
----
    # 1. 备份（APFS 瞬时 CoW 副本）
    cp -c Data/kl_store.duckdb Data/kl_store.duckdb.bak
    # 2. 试跑（只读）
    .venv/bin/python Script/migrate_mairui_volume_unit.py --dry-run
    # 3. 正式执行
    .venv/bin/python Script/migrate_mairui_volume_unit.py --yes-i-have-backup
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time

DEFAULT_DB = "Data/kl_store.duckdb"
DEFAULT_THREADS = 8
DEFAULT_MEMORY_LIMIT = "16GB"
DEFAULT_BATCH_CODES = 128
STAGING_SUFFIX = ".migrating"
INDEX_NAME = "idx_kline_type_autype_time"
HANDS_TO_SHARES = 100.0

_INDEX_PRED = "(code LIKE 'sh.000%' OR code LIKE 'sz.399%')"
_STOCK_PRED = "(code NOT LIKE 'sh.000%' AND code NOT LIKE 'sz.399%')"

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


def _total_rows(conn, table: str = "kline") -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _mairui_rows(conn, table: str = "kline") -> int:
    return int(
        conn.execute(f"SELECT COUNT(*) FROM {table} WHERE source = 'mairui'").fetchone()[0]
    )


def _distinct_sources(conn, table: str = "kline") -> list[tuple[str | None, int]]:
    rows = conn.execute(
        f"SELECT source, COUNT(*) FROM {table} GROUP BY source ORDER BY COUNT(*) DESC"
    ).fetchall()
    return [(None if src is None else str(src), int(cnt)) for src, cnt in rows]


def _check_single_table(conn) -> list[str]:
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema NOT IN ('information_schema', 'pg_catalog')"
    ).fetchall()
    return sorted(str(row[0]) for row in rows)


def _schema_counts(conn) -> tuple[int, int]:
    """返回 ``(primary_key_count, named_index_count)``。"""
    pk_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM duckdb_constraints() "
            "WHERE table_name = 'kline' AND constraint_type = 'PRIMARY KEY'"
        ).fetchone()[0]
    )
    index_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM duckdb_indexes() "
            "WHERE table_name = 'kline' AND index_name = ?",
            [INDEX_NAME],
        ).fetchone()[0]
    )
    return pk_count, index_count


def _median_ratios(conn, table: str = "kline") -> tuple[float | None, float | None, str, str]:
    """计算麦蕊个股/指数的量能比值中位数（优先 K_DAY，缺失时回退全周期）。

    - 个股：``MEDIAN(turnover / NULLIF(volume * close, 0))``（股 ≈ 1.0，手 ≈ 100.0）
    - 指数：``MEDIAN(turnover / NULLIF(volume, 0))``（元/股 ≈ 10~80，元/手 ≈ 1000~8000）
    """
    stock_scope = "K_DAY"
    stock_ratio = conn.execute(
        f"""
        SELECT MEDIAN(turnover / NULLIF(volume * close, 0))
        FROM {table}
        WHERE source = 'mairui' AND kl_type = 'K_DAY' AND {_STOCK_PRED}
        """
    ).fetchone()[0]
    if stock_ratio is None:
        stock_scope = "ALL"
        stock_ratio = conn.execute(
            f"""
            SELECT MEDIAN(turnover / NULLIF(volume * close, 0))
            FROM {table}
            WHERE source = 'mairui' AND {_STOCK_PRED}
            """
        ).fetchone()[0]

    index_scope = "K_DAY"
    index_ratio = conn.execute(
        f"""
        SELECT MEDIAN(turnover / NULLIF(volume, 0))
        FROM {table}
        WHERE source = 'mairui' AND kl_type = 'K_DAY' AND {_INDEX_PRED}
        """
    ).fetchone()[0]
    if index_ratio is None:
        index_scope = "ALL"
        index_ratio = conn.execute(
            f"""
            SELECT MEDIAN(turnover / NULLIF(volume, 0))
            FROM {table}
            WHERE source = 'mairui' AND {_INDEX_PRED}
            """
        ).fetchone()[0]

    return (
        None if stock_ratio is None else float(stock_ratio),
        None if index_ratio is None else float(index_ratio),
        stock_scope,
        index_scope,
    )


def _apply_memory_settings(conn, threads: int, memory_limit: str) -> None:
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
        _total_rows(conn)
        print(f"[检查] 备份可读：{backup}")
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[错误] 备份文件不可读/已损坏：{backup}：{e}", file=sys.stderr)
        return False
    finally:
        conn.close()


def _clone_file(src: str, dst: str) -> str:
    """优先使用 ``cp -c``（APFS CoW 克隆），失败则回退 ``shutil.copy2``。"""
    try:
        res = subprocess.run(
            ["cp", "-c", src, dst],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and os.path.exists(dst):
            return "cp -c (APFS CoW)"
    except FileNotFoundError:
        pass
    if os.path.exists(dst):
        os.remove(dst)
    shutil.copy2(src, dst)
    return "shutil.copy2"


def _remove_staging(path: str) -> None:
    for candidate in (path, f"{path}.wal"):
        if os.path.exists(candidate):
            os.remove(candidate)


def _mairui_codes(conn) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT code FROM kline WHERE source = 'mairui' ORDER BY code"
    ).fetchall()
    return [str(row[0]) for row in rows]


def _code_batches(codes: list[str], batch_codes: int):
    for idx in range(0, len(codes), batch_codes):
        start = codes[idx]
        end = codes[idx + batch_codes] if idx + batch_codes < len(codes) else None
        yield start, end


def _verify_new_db(
    path: str,
    expected_total: int,
    expected_mairui: int,
    expected_pk_count: int,
    expected_index_count: int,
    had_stock_ratio: bool,
    had_index_ratio: bool,
) -> tuple[float | None, float | None]:
    """重新打开新文件校验；不通过则抛异常，调用方不会替换旧库。"""
    conn = _connect(path, read_only=True)
    try:
        total = _total_rows(conn)
        mairui = _mairui_rows(conn)
        if total != expected_total or mairui != expected_mairui:
            raise RuntimeError(
                f"新库行数校验失败：总行数 {total:,}（期望 {expected_total:,}），"
                f"mairui 行数 {mairui:,}（期望 {expected_mairui:,}）"
            )
        pk_count, index_count = _schema_counts(conn)
        if pk_count != expected_pk_count:
            raise RuntimeError(f"新库主键数量异常：{pk_count}（期望 {expected_pk_count}）")
        if index_count != expected_index_count:
            raise RuntimeError(
                f"新库二级索引 {INDEX_NAME} 数量异常：{index_count}（期望 {expected_index_count}）"
            )
        stock_ratio, index_ratio, stock_scope, index_scope = _median_ratios(conn)
        if had_stock_ratio:
            if stock_ratio is None or not (0.5 <= stock_ratio <= 2.5):
                raise RuntimeError(
                    f"新库个股比值校验失败（{stock_scope}）："
                    f"turnover/(volume*close) 中位数={stock_ratio}，期望 [0.5, 2.5]"
                )
        if had_index_ratio:
            if index_ratio is None or index_ratio >= 200.0:
                raise RuntimeError(
                    f"新库指数比值校验失败（{index_scope}）："
                    f"turnover/volume 中位数={index_ratio}，期望 < 200"
                )
        return stock_ratio, index_ratio
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="存量麦蕊 K 线成交量单位迁移：手 → 股（volume * 100）"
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
        help=f"DuckDB 线程数（默认 {DEFAULT_THREADS}）",
    )
    parser.add_argument(
        "--memory-limit",
        default=DEFAULT_MEMORY_LIMIT,
        help=f"DuckDB 会话内存上限（默认 {DEFAULT_MEMORY_LIMIT}）",
    )
    parser.add_argument(
        "--batch-codes",
        type=int,
        default=DEFAULT_BATCH_CODES,
        help=f"每批 UPDATE 的代码数（默认 {DEFAULT_BATCH_CODES}）",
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
        return EXIT_DB_MISSING
    if os.path.exists(f"{db_path}.wal"):
        print(
            f"[错误] 检测到未清理的 WAL 文件：{db_path}.wal。\n"
            "       请先正常打开并关闭一次旧库完成 checkpoint，或确认没有写入进程后再试。",
            file=sys.stderr,
        )
        return EXIT_DB_ERROR

    print(f"库文件: {db_path}")
    print("迁移前请确认：")
    print("  1) 无后台灌数/写库进程（DuckDB 单写者）")
    print(f"  2) 已备份: cp -c {db_path} {db_path}.bak")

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
        except Exception as e:  # noqa: BLE001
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

        sources = _distinct_sources(old_conn)
        print("\nsource 分布：")
        for src, cnt in sources:
            print(f"  source={src if src is not None else 'NULL':<10} {cnt:>12,} 行")

        unexpected_sources = [s for s, _ in sources if s not in (None, "mairui")]
        if unexpected_sources:
            print(
                f"[警告] 发现非 NULL/mairui 的 source：{unexpected_sources}；"
                "本脚本仅处理 source='mairui'。",
                file=sys.stderr,
            )

        before_total = _total_rows(old_conn)
        before_mairui = _mairui_rows(old_conn)
        before_pk_count, before_index_count = _schema_counts(old_conn)

        if before_mairui == 0:
            print("\n[完成] 没有 source='mairui' 的行，无需迁移（幂等）。")
            return EXIT_OK

        stock_ratio, index_ratio, stock_scope, index_scope = _median_ratios(old_conn)
        print(
            f"\n迁移前比值：\n"
            f"  个股 turnover/(volume*close) 中位数 ({stock_scope}): "
            f"{f'{stock_ratio:.4f}' if stock_ratio is not None else 'N/A'}\n"
            f"  指数 turnover/volume         中位数 ({index_scope}): "
            f"{f'{index_ratio:.2f}' if index_ratio is not None else 'N/A'}"
        )

        # 幂等防重跑守卫
        if stock_ratio is not None:
            if stock_ratio < 10.0:
                if index_ratio is None or index_ratio < 200.0:
                    print("\n[完成] 检测到麦蕊成交量已为「股」口径，跳过迁移（幂等）。")
                    return EXIT_OK
                print(
                    f"\n[错误] 检测到异常混合状态：个股比值={stock_ratio:.4f} (<10，像股)，"
                    f"但指数比值={index_ratio:.2f} (>=200，像手)。已中止，请人工排查。",
                    file=sys.stderr,
                )
                return EXIT_DB_ERROR
            if 10.0 <= stock_ratio <= 40.0:
                print(
                    f"\n[错误] 检测到异常中间状态：个股比值={stock_ratio:.4f} 落在 [10, 40]。"
                    "已中止，请人工排查。",
                    file=sys.stderr,
                )
                return EXIT_DB_ERROR
        elif index_ratio is not None:
            if index_ratio < 200.0:
                print("\n[完成] 检测到麦蕊指数成交量已为「股」口径，跳过迁移（幂等）。")
                return EXIT_OK
        else:
            print(
                "\n[错误] 无法计算个股或指数的成交额/成交量比值，拒绝盲目乘以 100。",
                file=sys.stderr,
            )
            return EXIT_DB_ERROR

        codes = _mairui_codes(old_conn)
        batches = list(_code_batches(codes, args.batch_codes))
        print(
            f"\n将把 {before_mairui:,} 行 source='mairui'（{len(codes)} 个代码）"
            f"的 volume 乘以 100（分 {len(batches)} 批，每批 {args.batch_codes} 个代码）。"
        )

        if args.dry_run:
            print("[dry-run] 未写库。去掉 --dry-run 并加 --yes-i-have-backup 正式执行。")
            return EXIT_OK

        old_conn.close()
        old_conn = None

        _remove_staging(staging_path)
        t_all = time.monotonic()
        try:
            clone_mode = _clone_file(db_path, staging_path)
            print(f"\n已创建副本 {staging_path}（方式：{clone_mode}）")

            new_conn = _connect(staging_path, read_only=False)
            _apply_memory_settings(new_conn, args.threads, args.memory_limit)
            print(
                f"DuckDB 会话设置：threads={args.threads}，"
                f"memory_limit={args.memory_limit}，preserve_insertion_order=false"
            )

            total_updated = 0
            for idx, (start_code, end_code) in enumerate(batches, 1):
                t0 = time.monotonic()
                if end_code is not None:
                    res = new_conn.execute(
                        """
                        UPDATE kline
                        SET volume = volume * 100.0
                        WHERE code >= ? AND code < ?
                          AND source = 'mairui'
                          AND volume IS NOT NULL
                        """,
                        [start_code, end_code],
                    ).fetchone()
                    range_text = f"[{start_code}, {end_code})"
                else:
                    res = new_conn.execute(
                        """
                        UPDATE kline
                        SET volume = volume * 100.0
                        WHERE code >= ?
                          AND source = 'mairui'
                          AND volume IS NOT NULL
                        """,
                        [start_code],
                    ).fetchone()
                    range_text = f">= {start_code}"
                updated = int(res[0]) if res else 0
                total_updated += updated
                print(
                    f"[{idx}/{len(batches)}] code {range_text}: "
                    f"更新 {updated:,} 行（{time.monotonic() - t0:.2f}s）",
                    flush=True,
                )

            print(f"\n更新完成（累计 {total_updated:,} 行），正在 CHECKPOINT…", flush=True)
            new_conn.execute("CHECKPOINT")
            new_conn.close()
            new_conn = None

            if os.path.exists(f"{staging_path}.wal"):
                raise RuntimeError(f"新库关闭后仍残留 WAL 文件：{staging_path}.wal")

            after_stock, after_index = _verify_new_db(
                staging_path,
                expected_total=before_total,
                expected_mairui=before_mairui,
                expected_pk_count=before_pk_count,
                expected_index_count=before_index_count,
                had_stock_ratio=stock_ratio is not None,
                had_index_ratio=index_ratio is not None,
            )
            print(
                f"[校验通过] 总行数={before_total:,}，mairui={before_mairui:,}，"
                f"个股比值={f'{after_stock:.4f}' if after_stock is not None else 'N/A'}，"
                f"指数比值={f'{after_index:.2f}' if after_index is not None else 'N/A'}"
            )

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
                f"\n[错误] 迁移失败，旧库未替换（可重跑）：{e}",
                file=sys.stderr,
            )
            return EXIT_DB_ERROR

        print(
            f"\n[完成] 新库已原子替换 {db_path}（总耗时 {time.monotonic() - t_all:.1f}s）。"
            f"如已确认无误，可自行删除备份 {db_path}.bak。"
        )
        return EXIT_OK
    except Exception as e:  # noqa: BLE001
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
