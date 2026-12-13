# -*- coding: utf-8 -*-
"""板块 K 线（``bk.*``）不得进入个股链路的隔离护栏。

Phase 7.4 把板块 K 线落在**共享** ``kline`` 表（``bk.BK0995`` / ``autype='NONE'``）。主键
不冲突不等于枚举口径隔离：所有「不带 code 过滤」的全表扫描都会把板块当个股，
最严重的是 ``catch_up`` 的 ``list_stale_keys`` —— 它会给板块跑个股补算，并把
板块买卖点写进 ``bsp_index``（Phase 7 计划明令禁止，会污染 Phase 5 胜率统计）。

本文件钉住四处枚举的排除谓词（第二轮 review 7.2–7.4 C1）。
"""

from __future__ import annotations

import pandas as pd
import pytest

from ChanAnalyse.DataAPI.KLineStore import KLineStore
from ChanAnalyse.DataAPI.sector_code import exclude_sectors_sql

SECTOR_CODE = "bk.BK0995"
STOCK_CODE = "sh.600519"


@pytest.fixture
def mixed_kline_db(tmp_path):
    """建一个同时含个股与板块 K 线的库。"""
    db_path = str(tmp_path / "mixed.duckdb")
    rows = [
        {
            "code": STOCK_CODE,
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
        },
        {
            "code": SECTOR_CODE,
            "klu": "K_DAY",
            "kl_type": "K_DAY",
            "autype": "NONE",
            "time_key": "2026-12-11 00:00:00",
            "open": 1372.91,
            "high": 1400.36,
            "low": 1347.75,
            "close": 1374.01,
            "volume": 41358751.0,
            "amount": 8.9e10,
            "source": "eastmoney",
        },
    ]
    with KLineStore(db_path) as store:
        assert store.upsert(pd.DataFrame(rows)) == 2
    return db_path


def test_exclude_sectors_sql_shape():
    """谓词只拼列名，前缀与采集侧一致（``bk.``）。"""
    assert exclude_sectors_sql() == "code NOT LIKE 'bk.%'"
    assert exclude_sectors_sql("k.code") == "k.code NOT LIKE 'bk.%'"


def test_list_stale_keys_excludes_sectors(mixed_kline_db, monkeypatch):
    """``catch_up`` 的键枚举不得包含板块（否则会给板块写 bsp_index）。"""
    from WebAPI import incremental_engine

    monkeypatch.setattr(incremental_engine, "_duckdb_path", lambda: mixed_kline_db)
    monkeypatch.setattr(incremental_engine, "_load_cursor_map", lambda: {})
    # 无 PG 时 exclude_st_codes 会失败关闭抛错；本用例只测 code 枚举隔离。
    from WebAPI import stock_store

    monkeypatch.setattr(stock_store, "exclude_st_codes", lambda codes: list(codes))

    keys = incremental_engine.list_stale_keys(force=True)

    codes = {code for code, _period, _autype in keys}
    assert STOCK_CODE in codes
    assert SECTOR_CODE not in codes, f"板块码混入个股补算链路：{keys}"


def test_scheduler_list_all_codes_excludes_sectors(mixed_kline_db, monkeypatch):
    """策略调度枚举不得把板块当个股。"""
    from WebAPI.strategy_engines import scheduler

    monkeypatch.setattr(scheduler, "_duckdb_path", lambda: mixed_kline_db)
    # 隔离 PG：exclude_st_codes 在无 PG 时原样返回。
    from WebAPI import stock_store

    monkeypatch.setattr(stock_store, "exclude_st_codes", lambda codes: list(codes))

    codes = scheduler.list_all_codes()
    assert STOCK_CODE in codes
    assert SECTOR_CODE not in codes


def test_list_duckdb_targets_excludes_sectors(mixed_kline_db):
    """stock 主数据同步不得把板块计入。"""
    from Data.sync_stock_master import list_duckdb_targets

    targets = list_duckdb_targets(mixed_kline_db)
    assert STOCK_CODE in targets
    assert SECTOR_CODE not in targets
