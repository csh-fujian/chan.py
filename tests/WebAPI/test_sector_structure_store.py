# -*- coding: utf-8 -*-
"""`sector_structure` store 测试（Phase 7 Task 7.6）。

PG 用例无 `TEST_PG_DSN` 时 skip（属预期）；失败开放用例不需要 PG。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.conftest import use_pg
from WebAPI import sector_structure_store as store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")
_REPO_ROOT = Path(__file__).resolve().parents[2]

_EXPECTED_COLUMNS = [
    "sector_code",
    "kl_type",
    "trade_date",
    "has_bsp",
    "bsp_types",
    "bsp_is_buy",
    # 2026-12-13 review C1 补列：买卖点日期与笔确认状态（Phase 4 按新鲜度过滤）。
    "bsp_date",
    "bsp_is_sure",
    "last_zs_high",
    "last_zs_low",
    "price",
    "structure_json",
    "updated_at",
]


def _row(**overrides) -> dict:
    row = {
        "sector_code": "BK0995",
        "kl_type": "K_DAY",
        "trade_date": "2024-10-28",
        "has_bsp": True,
        "bsp_types": "2,3a",
        "bsp_is_buy": True,
        "last_zs_high": 105.0,
        "last_zs_low": 95.0,
        "price": 103.0,
        "structure_json": {
            "bi_count": 2,
            "last_bsp": {"types": ["2", "3a"], "date": "2024-10-28"},
        },
    }
    row.update(overrides)
    return row


# ----------------------------------------------------------------------
# 失败开放（无需 PG）
# ----------------------------------------------------------------------
def test_upsert_fail_open_when_pg_unavailable(monkeypatch):
    monkeypatch.setattr(store, "_get_pg_conn", lambda: None)

    assert store.upsert_sector_structure(_row()) is False
    assert store.bulk_upsert_sector_structures([_row(), _row()]) == 0
    assert store.get_sector_structure("BK0995", "K_DAY", "2024-10-28") is None
    # _ensure_tables 在无连接时也是 no-op，不抛异常
    store._ensure_tables()


def test_bulk_upsert_empty_rows_is_noop(monkeypatch):
    def _boom():
        raise AssertionError("空批次不应碰 PG")

    monkeypatch.setattr(store, "_get_pg_conn", _boom)
    assert store.bulk_upsert_sector_structures([]) == 0


# ----------------------------------------------------------------------
# DDL 一致性（无需 PG）：update-win.sql 是变更记录的真相来源
# ----------------------------------------------------------------------
def test_update_win_sql_documents_sector_structure():
    sql = (_REPO_ROOT / "WebAPI" / "update-win.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS sector_structure" in sql
    for column in _EXPECTED_COLUMNS:
        assert column in sql, f"update-win.sql 缺少列 {column}"
    assert "idx_sector_structure_date" in sql
    assert "idx_sector_structure_kl_date" in sql
    # 板块结构绝不写个股买卖点索引表
    assert "bsp_index" not in store._UPSERT_SQL


# ----------------------------------------------------------------------
# PG 用例
# ----------------------------------------------------------------------
@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_ensure_tables_idempotent(pg_conn, monkeypatch):
    use_pg(monkeypatch, store, pg_conn)

    store._ensure_tables()
    store._ensure_tables()  # 第二次必须不报错（IF NOT EXISTS）

    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'sector_structure' "
            "ORDER BY ordinal_position"
        )
        columns = [r[0] for r in cur.fetchall()]
        cur.execute(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname = current_schema() AND tablename = 'sector_structure'"
        )
        indexes = {r[0] for r in cur.fetchall()}

    assert columns == _EXPECTED_COLUMNS
    assert "idx_sector_structure_date" in indexes
    assert "idx_sector_structure_kl_date" in indexes


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_upsert_is_idempotent_per_primary_key(pg_conn, monkeypatch):
    use_pg(monkeypatch, store, pg_conn)

    assert store.upsert_sector_structure(_row(price=103.0)) is True
    assert store.upsert_sector_structure(_row(price=111.0, has_bsp=False)) is True

    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*), max(price), bool_or(has_bsp) FROM sector_structure")
        count, price, has_bsp = cur.fetchone()

    assert count == 1
    assert price == 111.0
    assert has_bsp is False


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_structure_json_roundtrip(pg_conn, monkeypatch):
    use_pg(monkeypatch, store, pg_conn)
    structure = {"bi_count": 2, "note": "板块/结构", "nested": {"low": 95.0}}
    store.upsert_sector_structure(_row(structure_json=structure))

    got = store.get_sector_structure("BK0995", "K_DAY", "2024-10-28")

    assert got is not None
    assert got["trade_date"] == "2024-10-28"
    assert got["structure_json"] == structure


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_get_missing_returns_none(pg_conn, monkeypatch):
    use_pg(monkeypatch, store, pg_conn)

    assert store.get_sector_structure("BK9999", "K_DAY", "2024-10-28") is None


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_bulk_upsert_commits_all_rows(pg_conn, monkeypatch):
    use_pg(monkeypatch, store, pg_conn)

    written = store.bulk_upsert_sector_structures([
        _row(sector_code="BK0995"),
        _row(sector_code="BK0812", kl_type="K_60M"),
    ])

    assert written == 2
    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM sector_structure")
        assert cur.fetchone()[0] == 2
