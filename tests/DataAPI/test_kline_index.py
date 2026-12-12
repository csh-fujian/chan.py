# -*- coding: utf-8 -*-
"""``kline`` 索引（Phase 2 Task 2.9）的 DDL 契约。

实测结论（1375 万行：日线 175 万 + 分钟 1200 万，见 ``KLineStore._LAZY_INDEXES``
的注释）：加索引后水位查询、窗口取数、``INSERT OR REPLACE`` **三项全部变快**，
因此保留索引。

本文件只钉住「写模式建、只读不建、重复执行幂等」三条 DDL 契约；
性能数字不进自动化断言（机器差异大），记录在 ``KLineStore._LAZY_INDEXES``。
"""

from __future__ import annotations

import os

import pytest

from ChanAnalyse.DataAPI.KLineStore import KLineStore

_INDEX_NAME = "idx_kline_type_autype_time"


def _index_names(db_path: str) -> set[str]:
    """读库内索引名（用只读连接，不触发任何 DDL）。"""
    with KLineStore(db_path, read_only=True) as store:
        with store._open() as conn:
            rows = conn.execute(
                "SELECT index_name FROM duckdb_indexes() "
                "WHERE table_name = 'kline'"
            ).fetchall()
    return {row[0] for row in rows}


def test_index_created_in_write_mode(tmp_path):
    """写模式打开（含 ``:memory:`` 之外的路径）会建好 ``(kl_type,autype,time_key)`` 索引。"""
    db_path = str(tmp_path / "k.duckdb")
    KLineStore(db_path)  # 写模式：建表 + 补列 + 建索引
    assert _INDEX_NAME in _index_names(db_path)


def test_memory_db_also_gets_index():
    """内存库同样走 ``_ensure_schema``，索引存在。"""
    with KLineStore(":memory:") as store:
        with store._open() as conn:
            rows = conn.execute(
                "SELECT index_name FROM duckdb_indexes() "
                "WHERE table_name = 'kline'"
            ).fetchall()
    assert _INDEX_NAME in {row[0] for row in rows}


def test_read_only_does_not_create_index(tmp_path):
    """库里没有索引时，只读打开不得创建它（只读连接不能迁移）。"""
    db_path = str(tmp_path / "k.duckdb")
    assert os.path.exists(db_path) is False
    # 先用裸 duckdb 建表（不经过 KLineStore，因此没有索引）。
    import duckdb

    conn = duckdb.connect(db_path)
    conn.execute(
        "CREATE TABLE kline ("
        "code VARCHAR, klu VARCHAR, kl_type VARCHAR, autype VARCHAR, "
        "time_key TIMESTAMP, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, "
        "volume DOUBLE, amount DOUBLE, source VARCHAR, "
        "PRIMARY KEY (code, kl_type, autype, time_key))"
    )
    conn.close()

    with KLineStore(db_path, read_only=True) as store:
        # 触发一次查询路径，确认只读打开不会偷偷执行 DDL。
        store.execute("SELECT count(*) FROM kline")

    assert _INDEX_NAME not in _index_names(db_path)


def test_duplicate_schema_initialization_is_idempotent(tmp_path):
    """重复以写模式打开（索引已存在）不报错，且索引只有一个。"""
    db_path = str(tmp_path / "k.duckdb")
    for _ in range(3):
        KLineStore(db_path)
    with KLineStore(db_path, read_only=True) as store:
        with store._open() as conn:
            rows = conn.execute(
                "SELECT count(*) FROM duckdb_indexes() "
                "WHERE index_name = ?",
                [_INDEX_NAME],
            ).fetchone()
    assert rows[0] == 1


@pytest.mark.parametrize("use_memory", [False, True])
def test_upsert_still_works_with_index(tmp_path, use_memory):
    """索引存在时写入/读回仍按主键幂等（防止索引破坏 INSERT OR REPLACE）。"""
    import pandas as pd

    db_path = ":memory:" if use_memory else str(tmp_path / "k.duckdb")
    with KLineStore(db_path) as store:
        df = pd.DataFrame(
            [
                {
                    "code": "sz.000001",
                    "klu": "K_DAY",
                    "kl_type": "K_DAY",
                    "autype": "QFQ",
                    "time_key": "2026-12-11 00:00:00",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.9,
                    "close": 10.2,
                    "volume": 1000.0,
                    "amount": 1e7,
                    "source": "mairui",
                }
            ]
        )
        assert store.upsert(df) == 1
        # 同主键再写一次：不新增行，值被覆盖
        df.loc[0, "close"] = 10.9
        assert store.upsert(df) == 1
        out = store.query("sz.000001", "K_DAY", "QFQ")
    assert len(out) == 1
    assert out["close"].iloc[0] == 10.9
