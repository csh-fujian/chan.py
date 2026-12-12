# -*- coding: utf-8 -*-
"""板块 K 线落 DuckDB 测试（独立 code 空间）。

全部使用 ``tmp_db_path`` 临时库：不触网、不碰默认库 ``Data/kl_store.duckdb``。
重点断言 ``bk.*`` code 空间、``autype='NONE'``（不得用 ``autype_for`` 的 QFQ）、
``source='eastmoney'``、幂等、与个股行不冲突、未走完月线不落。
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
import pytest

import Data.eastmoney_kline as emk
from ChanAnalyse.DataAPI.KLineStore import KLineStore

SECTOR = "BK0995"
CODE = "bk.BK0995"


@pytest.fixture(autouse=True)
def _disable_ipv4(monkeypatch):
    monkeypatch.setenv("EASTMONEY_FORCE_IPV4", "0")


def _row(time_key: str, close: float = 1374.01, turnover_rate=1.2) -> dict:
    return {
        "time_key": time_key,
        "open": close - 4.0,
        "high": close + 6.0,
        "low": close - 9.0,
        "close": close,
        "volume": 1000.0,
        "turnover": 2000.0,
        "turnover_rate": turnover_rate,
    }


class _FakeCalendar:
    def __init__(self, days):
        self.sessions = pd.DatetimeIndex([pd.Timestamp(d) for d in days])


def _dec_calendar() -> _FakeCalendar:
    return _FakeCalendar(pd.bdate_range("2026-11-01", "2026-12-31"))


@pytest.fixture
def store(tmp_db_path):
    s = KLineStore(tmp_db_path)
    try:
        yield s
    finally:
        s.close()


# ---------------------------------------------------------------- code 空间
def test_code_space_has_bk_prefix(store):
    rows = [_row("2026-12-11 00:00:00")]

    written = emk.ingest_sector_kline(rows, SECTOR, 101, store)

    assert written == 1
    df = store.query(CODE, "K_DAY", "NONE")
    assert len(df) == 1
    assert set(df["code"]) == {CODE}


def test_bk_prefix_in_input_not_doubled(store):
    emk.ingest_sector_kline([_row("2026-12-11 00:00:00")], "bk.BK0995", 101, store)

    assert len(store.query("bk.BK0995", "K_DAY", "NONE")) == 1


# ---------------------------------------------------------------- autype / source
def test_autype_is_none_not_qfq(store):
    emk.ingest_sector_kline([_row("2026-12-11 00:00:00")], SECTOR, 101, store)

    assert len(store.query(CODE, "K_DAY", "NONE")) == 1
    # 板块指数无复权概念：绝不能出现 QFQ 行（autype_for(K_DAY) 会返回 QFQ）。
    assert store.query(CODE, "K_DAY", "QFQ").empty
    assert store.execute(
        "SELECT DISTINCT autype FROM kline WHERE code = ?", [CODE]
    ) == [("NONE",)]


def test_source_is_eastmoney(store):
    emk.ingest_sector_kline([_row("2026-12-11 00:00:00")], SECTOR, 101, store)

    df = store.query(CODE, "K_DAY", "NONE")
    assert set(df["source"]) == {"eastmoney"}


# ---------------------------------------------------------------- 幂等
def test_upsert_is_idempotent(store):
    rows = [_row("2026-12-10 00:00:00", 1300.0), _row("2026-12-11 00:00:00", 1374.01)]

    emk.ingest_sector_kline(rows, SECTOR, 101, store)
    emk.ingest_sector_kline(rows, SECTOR, 101, store)

    df = store.query(CODE, "K_DAY", "NONE")
    assert len(df) == 2

    # 同主键再写一次：覆盖而不新增。
    emk.ingest_sector_kline(
        [_row("2026-12-11 00:00:00", 1400.0)], SECTOR, 101, store
    )
    df = store.query(CODE, "K_DAY", "NONE")
    assert len(df) == 2
    assert df.loc[df["time_key"] == "2026-12-11 00:00:00", "close"].iloc[0] == 1400.0


# ---------------------------------------------------------------- 与个股行隔离
def test_does_not_collide_with_stock_rows(store):
    stock = pd.DataFrame([{
        "code": "sz.000001",
        "kl_type": "K_DAY",
        "autype": "QFQ",
        "time_key": "2026-12-11 00:00:00",
        "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5,
        "volume": 1.0, "turnover": 2.0, "turnover_rate": 0.5,
        "source": "mairui",
    }])
    store.upsert(stock)

    emk.ingest_sector_kline([_row("2026-12-11 00:00:00")], SECTOR, 101, store)

    stock_df = store.query("sz.000001", "K_DAY", "QFQ")
    sector_df = store.query(CODE, "K_DAY", "NONE")
    assert len(stock_df) == 1
    assert len(sector_df) == 1
    assert stock_df["close"].iloc[0] == 10.5
    assert sector_df["close"].iloc[0] == 1374.01
    assert store.execute("SELECT count(*) FROM kline") == [(2,)]


# ---------------------------------------------------------------- 周 / 月
def test_week_kl_type_mapping(store):
    cal = _dec_calendar()
    now = datetime(2026, 12, 12, 16, 0)  # 周六，12-11 所在周已走完

    emk.ingest_sector_kline(
        [_row("2026-12-11 00:00:00")], SECTOR, 102, store,
        calendar=cal, now=now,
    )

    assert len(store.query(CODE, "K_WEEK", "NONE")) == 1


def test_unfinished_week_not_persisted(store):
    rows = [
        _row("2026-12-11 00:00:00", 1392.55),
        _row("2026-12-18 00:00:00", 1410.0),  # 未来周五，数据不完整
    ]
    cal = _dec_calendar()
    now = datetime(2026, 12, 16, 16, 0)  # 周三

    emk.ingest_sector_kline(
        rows, SECTOR, 102, store, calendar=cal, now=now,
    )

    df = store.query(CODE, "K_WEEK", "NONE")
    assert list(df["time_key"]) == ["2026-12-11 00:00:00"]


def test_unfinished_period_not_persisted(store):
    rows = [
        _row("2026-11-30 00:00:00", 1310.0),
        _row("2026-12-11 00:00:00", 1374.01),  # 12 月未走完
    ]
    cal = _dec_calendar()
    now = datetime(2026, 12, 12, 16, 0)

    emk.ingest_sector_kline(
        rows, SECTOR, 103, store, calendar=cal, now=now,
    )

    df = store.query(CODE, "K_MON", "NONE")
    assert list(df["time_key"]) == ["2026-11-30 00:00:00"]


def test_finished_month_is_persisted(store):
    cal = _dec_calendar()
    now = datetime(2026, 12, 12, 16, 0)

    written = emk.ingest_sector_kline(
        [_row("2026-11-30 00:00:00", 1310.0)],
        SECTOR, 103, store, calendar=cal, now=now,
    )

    assert written == 1
    assert len(store.query(CODE, "K_MON", "NONE")) == 1


# ---------------------------------------------------------------- 换手率
def test_turnover_rate_may_be_null(store):
    emk.ingest_sector_kline(
        [_row("2026-12-11 00:00:00", turnover_rate=None)], SECTOR, 101, store,
    )

    df = store.query(CODE, "K_DAY", "NONE")
    assert len(df) == 1
    assert pd.isna(df["turnover_rate"].iloc[0])


def test_empty_rows_writes_nothing(store):
    assert emk.ingest_sector_kline([], SECTOR, 101, store) == 0
    assert store.execute("SELECT count(*) FROM kline") == [(0,)]
