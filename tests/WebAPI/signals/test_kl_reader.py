"""kl_reader 降级契约：不可用/无数据返回空，不抛出。"""

from __future__ import annotations

from WebAPI.signals import kl_reader


def test_daily_bars_unknown_code_returns_empty():
    assert kl_reader.daily_bars("__no_such_code__") == []


def test_daily_bars_never_raises_for_bad_filters():
    assert kl_reader.daily_bars("sz.000001", start="not-a-date") == []


def test_latest_daily_bar_date_is_date_or_none():
    value = kl_reader.latest_daily_bar_date()
    assert value is None or (
        isinstance(value, str) and len(value) == 10 and value[4] == "-"
    )


def test_readers_survive_store_construction_failure(monkeypatch):
    """🔴 r2：连接**构造**异常也按空处理（失败开放要覆盖「拿不到 store」）。"""

    def boom():
        raise RuntimeError("构造失败")

    monkeypatch.setattr(kl_reader, "_duck_store", boom)

    assert kl_reader.sector_daily_range("2026-12-01", "2026-12-11") == []
    assert kl_reader.sector_daily("2026-12-11") == []
    assert kl_reader.market_daily_series("2026-12-01", "2026-12-11") == []


def test_sector_daily_range_orders_by_date_then_sector_code(monkeypatch):
    """🔴 r2：区间查询带次级排序，同日多行次序稳定（并列净流入的排名才可复现）。"""
    seen: dict = {}

    class Recorder:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def query_between(
            self, table, column, start, end, *, where=None, order_by=None
        ):
            seen["args"] = (table, column, start, end, where, order_by)
            return []

    monkeypatch.setattr(kl_reader, "_duck_store", lambda: Recorder())

    assert kl_reader.sector_daily_range("2026-12-01", "2026-12-11") == []
    assert seen["args"][5] == "trade_date, sector_code"
    # sector_type 过滤照旧透传
    kl_reader.sector_daily_range("2026-12-01", "2026-12-11", "concept")
    assert seen["args"][4] == {"sector_type": "concept"}


def test_sector_daily_range_real_duckdb_multiday_and_filter(tmp_path, monkeypatch):
    """真实 DuckDB：多日 + ``sector_type`` 过滤 + 同日按板块码排序（C5）。"""
    import pandas as pd

    from ChanAnalyse.DataAPI.DuckStore import DuckStore
    from WebAPI import config

    path = str(tmp_path / "t.duckdb")
    store = DuckStore(path)
    store.ensure_tables()
    store.upsert(
        "sector_daily",
        pd.DataFrame(
            [
                {"trade_date": "2026-12-10", "sector_type": "concept",
                 "sector_code": "BK0002", "net_inflow": 2.0},
                {"trade_date": "2026-12-10", "sector_type": "csrc_industry",
                 "sector_code": "BK0009", "net_inflow": 9.0},
                {"trade_date": "2026-12-11", "sector_type": "concept",
                 "sector_code": "BK0002", "net_inflow": 3.0},
                {"trade_date": "2026-12-11", "sector_type": "concept",
                 "sector_code": "BK0001", "net_inflow": 1.0},
            ]
        ),
    )
    monkeypatch.setattr(config, "DUCKDB_PATH", path)

    rows = kl_reader.sector_daily_range("2026-12-10", "2026-12-11", "concept")

    assert [(row["trade_date"], row["sector_code"]) for row in rows] == [
        ("2026-12-10", "BK0002"),
        ("2026-12-11", "BK0001"),
        ("2026-12-11", "BK0002"),
    ]
    assert kl_reader.sector_daily_latest_date() == "2026-12-11"
    assert kl_reader.sector_daily_latest_date() is not None
