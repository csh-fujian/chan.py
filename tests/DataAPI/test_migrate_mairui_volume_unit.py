# -*- coding: utf-8 -*-
"""Script/migrate_mairui_volume_unit.py 单元测试（临时 DuckDB，不触碰生产库）。"""

from __future__ import annotations

import duckdb
import pytest

from Script import migrate_mairui_volume_unit as mig


def _create_sample_db(path):
    conn = duckdb.connect(str(path))
    conn.execute(
        """
        CREATE TABLE kline (
            code          VARCHAR,
            kl_type       VARCHAR,
            autype        VARCHAR,
            time_key      VARCHAR,
            open          DOUBLE,
            high          DOUBLE,
            low           DOUBLE,
            close         DOUBLE,
            volume        DOUBLE,
            turnover      DOUBLE,
            turnover_rate DOUBLE,
            source        VARCHAR,
            PRIMARY KEY (code, kl_type, autype, time_key)
        )
        """
    )
    conn.execute(
        f"CREATE INDEX {mig.INDEX_NAME} ON kline(kl_type, autype, time_key)"
    )
    rows = [
        # source IS NULL 个股（已是「股」）
        ("sh.603712", "K_DAY", "QFQ", "2026-09-23 00:00:00", 11.8, 11.9, 11.5, 11.54, 11080385.0, 128580711.65, 1.4, None),
        # source = 'mairui' 个股（待迁移：手）
        ("sh.603712", "K_DAY", "QFQ", "2026-09-24 00:00:00", 11.5, 11.6, 11.3, 11.41, 68935.0, 79326603.0, None, "mairui"),
        ("sh.603712", "K_DAY", "QFQ", "2026-10-14 00:00:00", 11.6, 12.2, 11.5, 12.12, 400887.0, 485529280.0, None, "mairui"),
        ("sh.603712", "K_5M", "NONE", "2026-10-14 15:00:00", 12.1, 12.15, 12.05, 12.12, 5000.0, 6060000.0, None, "mairui"),
        # volume = 0.0 行
        ("sz.000001", "K_DAY", "QFQ", "2026-10-14 00:00:00", 10.0, 10.0, 10.0, 10.0, 0.0, 0.0, None, "mairui"),
        # source = 'mairui' 指数（待迁移：手，turnover/volume ≈ 1466 元/手）
        ("sh.000001", "K_DAY", "QFQ", "2026-12-18 00:00:00", 3610.0, 3630.0, 3600.0, 3619.74, 423009350.0, 620427172292.1, None, "mairui"),
    ]
    conn.executemany(
        "INSERT INTO kline VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.close()


def _fetch_map(path):
    conn = duckdb.connect(str(path), read_only=True)
    try:
        rows = conn.execute(
            "SELECT code, kl_type, time_key, volume, source FROM kline ORDER BY code, kl_type, time_key"
        ).fetchall()
        return {(r[0], r[1], r[2]): (r[3], r[4]) for r in rows}
    finally:
        conn.close()


def test_dry_run_does_not_modify_db(tmp_path):
    db = tmp_path / "kl_store.duckdb"
    _create_sample_db(db)
    before = _fetch_map(db)

    rc = mig.main(["--db", str(db), "--dry-run"])

    assert rc == mig.EXIT_OK
    assert _fetch_map(db) == before


def test_refuses_without_backup_flag(tmp_path):
    db = tmp_path / "kl_store.duckdb"
    _create_sample_db(db)
    before = _fetch_map(db)

    rc = mig.main(["--db", str(db)])

    assert rc == mig.EXIT_BACKUP_UNCONFIRMED
    assert _fetch_map(db) == before


def test_migrate_scales_only_mairui_and_is_idempotent(tmp_path):
    db = tmp_path / "kl_store.duckdb"
    _create_sample_db(db)

    rc = mig.main(["--db", str(db), "--yes-i-have-backup", "--batch-codes", "2"])
    assert rc == mig.EXIT_OK

    after = _fetch_map(db)
    # source IS NULL 保持不变
    assert after[("sh.603712", "K_DAY", "2026-09-23 00:00:00")] == (11080385.0, None)
    # mairui 个股与分钟线乘 100
    assert after[("sh.603712", "K_DAY", "2026-09-24 00:00:00")] == (6893500.0, "mairui")
    assert after[("sh.603712", "K_DAY", "2026-10-14 00:00:00")] == (40088700.0, "mairui")
    assert after[("sh.603712", "K_5M", "2026-10-14 15:00:00")] == (500000.0, "mairui")
    # 0.0 仍为 0.0
    assert after[("sz.000001", "K_DAY", "2026-10-14 00:00:00")] == (0.0, "mairui")
    # 指数乘 100
    assert after[("sh.000001", "K_DAY", "2026-12-18 00:00:00")] == (42300935000.0, "mairui")

    # 主键与二级索引保持完整
    conn = duckdb.connect(str(db), read_only=True)
    try:
        assert mig._schema_counts(conn) == (1, 1)
    finally:
        conn.close()

    # 二次重跑必须触发幂等守卫，数值不再乘 100
    rc2 = mig.main(["--db", str(db), "--yes-i-have-backup", "--batch-codes", "2"])
    assert rc2 == mig.EXIT_OK
    assert _fetch_map(db) == after


def test_aborts_on_mixed_anomaly(tmp_path):
    db = tmp_path / "kl_store.duckdb"
    _create_sample_db(db)
    conn = duckdb.connect(str(db))
    # 人工制造：个股已是股，但指数仍是手
    conn.execute(
        "UPDATE kline SET volume = volume * 100.0 "
        "WHERE source = 'mairui' AND code NOT LIKE 'sh.000%'"
    )
    conn.close()

    rc = mig.main(["--db", str(db), "--yes-i-have-backup"])
    assert rc == mig.EXIT_DB_ERROR
