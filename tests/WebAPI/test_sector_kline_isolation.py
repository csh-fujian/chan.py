# -*- coding: utf-8 -*-
"""板块 K 线（``bk.*``）不得进入个股链路的隔离护栏。

Phase 7.4 把板块 K 线落在**共享** ``kline`` 表（``bk.BK0995`` / ``autype='NONE'``）。主键
不冲突不等于枚举口径隔离：所有「不带 code 过滤」的全表扫描都会把板块当个股，
最严重的是 ``catch_up`` 的 ``list_stale_keys`` —— 它会给板块跑个股补算，并把
板块买卖点写进 ``bsp_index``（Phase 7 计划明令禁止，会污染 Phase 5 胜率统计）。

本文件钉住五处枚举的排除谓词（第二轮 review 7.2–7.4 C1）：
``catch_up`` 的 ``list_stale_keys``、策略调度的 ``list_all_codes``、
stock 主数据同步的 ``list_duckdb_targets``、灌数标的的
``kl_reader.list_daily_codes``，以及 ``/stocks/status`` 的统计查询。
"""

from __future__ import annotations

import pandas as pd
import pytest

from ChanAnalyse.DataAPI.KLineStore import KLineStore
from ChanAnalyse.DataAPI.sector_code import exclude_sectors_sql

SECTOR_CODE = "bk.BK0995"
STOCK_CODE = "sh.600519"


def _bar(code: str, autype: str, source: str, close: float) -> dict:
    return {
        "code": code,
        "klu": "K_DAY",
        "kl_type": "K_DAY",
        "autype": autype,
        "time_key": "2026-12-11 00:00:00",
        "open": close - 1.0,
        "high": close + 26.35,
        "low": close - 26.26,
        "close": close,
        "volume": 1000.0,
        "amount": 1e7,
        "source": source,
    }


@pytest.fixture
def mixed_kline_db(tmp_path):
    """建一个同时含个股与板块 K 线的库（板块按真实口径落 ``autype='NONE'``）。"""
    db_path = str(tmp_path / "mixed.duckdb")
    rows = [
        _bar(STOCK_CODE, "QFQ", "mairui", 10.2),
        _bar(SECTOR_CODE, "NONE", "eastmoney", 1374.01),
    ]
    with KLineStore(db_path) as store:
        assert store.upsert(pd.DataFrame(rows)) == 2
    return db_path


@pytest.fixture
def sector_qfq_db(tmp_path):
    """板块行**故意**落成 ``K_DAY/QFQ``。

    ``kl_reader.list_daily_codes`` 除了隔离谓词还带 ``autype='QFQ'`` 过滤；若板块
    行按真实口径落 ``autype='NONE'``，测试会因复权口径巧合而通过，**证明不了
    隔离谓词本身**。这里让板块行满足除 code 以外的全部条件。
    """
    db_path = str(tmp_path / "sector_qfq.duckdb")
    rows = [
        _bar(STOCK_CODE, "QFQ", "mairui", 10.2),
        _bar(SECTOR_CODE, "QFQ", "eastmoney", 1374.01),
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


def test_kl_reader_list_daily_codes_excludes_sectors(sector_qfq_db, monkeypatch):
    """灌数标的枚举不得把板块当个股（板块行连 autype 都故意给 QFQ）。"""
    from WebAPI import config
    from WebAPI.signals import kl_reader

    monkeypatch.setattr(config, "DUCKDB_PATH", sector_qfq_db)

    codes = kl_reader.list_daily_codes()

    assert STOCK_CODE in codes
    assert SECTOR_CODE not in codes, f"板块码混入个股灌数标的：{codes}"


def test_stocks_status_excludes_sectors(mixed_kline_db, monkeypatch):
    """``/stocks/status`` 统计的是个股：板块行不得计入 total_stocks / total_bars。"""
    from WebAPI import config
    from WebAPI.routers import stocks

    monkeypatch.setattr(config, "DUCKDB_PATH", mixed_kline_db)

    out = stocks._stocks_status_sync()

    assert out["total_stocks"] == 1, f"板块被计入个股数：{out}"
    assert out["total_bars"] == 1, f"板块 bar 被计入个股 bar 数：{out}"
