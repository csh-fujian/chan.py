# -*- coding: utf-8 -*-
"""分钟线 autype 迁移脚本测试：重建表、幂等、备份校验与失败保留原表。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_migrate():
    path = ROOT / "Script" / "migrate_minute_autype.py"
    spec = importlib.util.spec_from_file_location("migrate_minute_autype", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["migrate_minute_autype"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mig():
    return _load_migrate()


def _make_db(path: Path) -> None:
    con = duckdb.connect(str(path))
    con.execute(
        """
        CREATE TABLE kline (
            code VARCHAR NOT NULL,
            kl_type VARCHAR NOT NULL,
            autype VARCHAR NOT NULL,
            time_key VARCHAR NOT NULL,
            open DOUBLE,
            high DOUBLE,
            low DOUBLE,
            close DOUBLE,
            volume DOUBLE,
            turnover DOUBLE,
            turnover_rate DOUBLE,
            source VARCHAR,
            PRIMARY KEY (code, kl_type, autype, time_key)
        )
        """
    )
    con.execute(
        "CREATE INDEX idx_kline_type_autype_time ON kline(kl_type, autype, time_key)"
    )
    rows = [
        ("sh.600000", "K_5M", "QFQ", "2020-01-02 09:35:00",
         1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 0.0, "mairui"),
        ("sh.600000", "K_5M", "QFQ", "2020-02-03 09:35:00",
         1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 0.0, "mairui"),
        ("sh.600001", "K_60M", "QFQ", "2020-03-02 10:30:00",
         1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 0.0, "mairui"),
        # 日线不迁移
        ("sh.600002", "K_DAY", "QFQ", "2020-01-02 00:00:00",
         1.0, 1.0, 1.0, 1.0, 1.0, 1.5, 0.0, "mairui"),
        # 已经是 NONE 的分钟线保持不动
        ("sh.600003", "K_5M", "NONE", "2020-01-02 09:35:00",
         1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 0.0, "mairui"),
    ]
    con.executemany(
        "INSERT INTO kline VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows
    )
    con.close()


def _autypes(path: Path) -> dict[tuple[str, str, str], str]:
    con = duckdb.connect(str(path), read_only=True)
    try:
        rows = con.execute(
            "SELECT code, kl_type, time_key, autype FROM kline"
        ).fetchall()
    finally:
        con.close()
    return {(code, kt, tk): au for code, kt, tk, au in rows}


def test_rebuild_migration_and_idempotency(mig, tmp_path):
    db = tmp_path / "kline.duckdb"
    _make_db(db)

    assert mig.main([
        "--db", str(db), "--yes-i-have-backup", "--threads", "2",
    ]) == mig.EXIT_OK

    got = _autypes(db)
    assert got[("sh.600000", "K_5M", "2020-01-02 09:35:00")] == "NONE"
    assert got[("sh.600000", "K_5M", "2020-02-03 09:35:00")] == "NONE"
    assert got[("sh.600001", "K_60M", "2020-03-02 10:30:00")] == "NONE"
    assert got[("sh.600002", "K_DAY", "2020-01-02 00:00:00")] == "QFQ"
    assert got[("sh.600003", "K_5M", "2020-01-02 09:35:00")] == "NONE"

    con = duckdb.connect(str(db), read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM kline").fetchone()[0] == 5
        assert con.execute(
            "SELECT COUNT(*) FROM duckdb_indexes() "
            "WHERE table_name='kline' AND index_name='idx_kline_type_autype_time'"
        ).fetchone()[0] == 1
        assert con.execute(
            "SELECT COUNT(*) FROM duckdb_constraints() "
            "WHERE table_name='kline' AND constraint_type='PRIMARY KEY'"
        ).fetchone()[0] == 1
    finally:
        con.close()

    # 第二次运行：无 QFQ 分钟线，幂等成功
    assert mig.main([
        "--db", str(db), "--yes-i-have-backup", "--threads", "2",
    ]) == mig.EXIT_OK
    assert _autypes(db) == got


def test_dry_run_does_not_modify(mig, tmp_path):
    db = tmp_path / "kline.duckdb"
    _make_db(db)
    before = _autypes(db)

    assert mig.main(["--db", str(db), "--dry-run"]) == mig.EXIT_OK
    assert _autypes(db) == before


def test_corrupt_backup_is_rejected(mig, tmp_path):
    db = tmp_path / "kline.duckdb"
    _make_db(db)
    (tmp_path / "kline.duckdb.bak").write_text("not a valid DuckDB file", encoding="utf-8")
    before = _autypes(db)

    assert mig.main(["--db", str(db), "--yes-i-have-backup"]) == mig.EXIT_BACKUP_UNCONFIRMED
    assert _autypes(db) == before


def test_rebuild_failure_keeps_original_table(mig, tmp_path, monkeypatch):
    db = tmp_path / "kline.duckdb"
    _make_db(db)
    before = _autypes(db)

    real_connect = mig._connect

    class FailingPrimaryKey:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=None):
            if "ADD PRIMARY KEY" in sql.upper():
                raise RuntimeError("simulated OOM")
            if params is None:
                return self._conn.execute(sql)
            return self._conn.execute(sql, params)

        def close(self):
            self._conn.close()

    monkeypatch.setattr(
        mig, "_connect",
        lambda path, read_only: FailingPrimaryKey(real_connect(path, read_only)),
    )

    assert mig.main(["--db", str(db), "--yes-i-have-backup", "--threads", "2"]) == mig.EXIT_DB_ERROR
    assert _autypes(db) == before

    con = duckdb.connect(str(db), read_only=True)
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM duckdb_tables() WHERE table_name='kline_autype_migrating'"
        ).fetchone()[0] == 0
    finally:
        con.close()
