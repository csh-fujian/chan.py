# -*- coding: utf-8 -*-
"""分钟级 autype=NONE / 日线及以上 QFQ 的口径测试。

背景：麦蕊分钟级只有不复权数据（``n``），日线及以上才有前复权（``f``）。
分钟线统一用 ``AUTYPE.NONE``，否则同一主键下会静默混入两种复权口径。

本文件不触网、不连 PG、不碰默认库 ``Data/kl_store.duckdb``：三个调用点
（chan_service / incremental_engine / bsp_store）全部用 monkeypatch 的
假实现断言「经过 ``autype_for`` 且使用其返回值」。
"""

from __future__ import annotations

import pytest

from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE, autype_for

MINUTE_LEVELS = [
    KL_TYPE.K_1M,
    KL_TYPE.K_3M,
    KL_TYPE.K_5M,
    KL_TYPE.K_10M,
    KL_TYPE.K_15M,
    KL_TYPE.K_30M,
    KL_TYPE.K_60M,
]

DAILY_AND_ABOVE = [
    KL_TYPE.K_DAY,
    KL_TYPE.K_WEEK,
    KL_TYPE.K_MON,
    KL_TYPE.K_QUARTER,
    KL_TYPE.K_YEAR,
]


def test_minute_levels_use_none():
    """分钟级（含秒级）一律不复权——麦蕊分钟数据只有 ``n``。"""
    for kl_type in MINUTE_LEVELS:
        assert autype_for(kl_type) is AUTYPE.NONE, kl_type


def test_daily_and_above_keep_qfq():
    """日线及以上仍用前复权（麦蕊 ``f``），行为不变。"""
    for kl_type in DAILY_AND_ABOVE:
        assert autype_for(kl_type) is AUTYPE.QFQ, kl_type


def test_three_hardcoded_sites_call_the_helper(monkeypatch):
    """三个计算侧调用点都必须经过 ``autype_for``，不得再写死 ``AUTYPE.QFQ``。

    哨兵用 ``AUTYPE.HFQ``：只要任一调用点仍写死 QFQ，断言就会失败。
    """
    from WebAPI import bsp_store, chan_service, incremental_engine

    seen: list[KL_TYPE] = []

    def _fake(kl_type: KL_TYPE) -> AUTYPE:
        seen.append(kl_type)
        return AUTYPE.HFQ

    # ---- 1) chan_service._compute_chan ----
    monkeypatch.setattr(chan_service, "autype_for", _fake)
    monkeypatch.setattr(chan_service, "_make_chan_config", lambda: None)
    captured: dict = {}

    class _FakeChan:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(chan_service, "CChan", _FakeChan)

    chan_service._compute_chan("sz.000001", KL_TYPE.K_5M, "custom:fake")

    assert seen == [KL_TYPE.K_5M]
    assert captured["autype"] is AUTYPE.HFQ

    # ---- 2) incremental_engine.recompute_stock（周期解析后立刻定口径）----
    seen.clear()
    monkeypatch.setattr(incremental_engine, "autype_for", _fake)
    # PG 未配置：解析出 autype 之后才抛 RuntimeError，确认 helper 已先被调用。
    monkeypatch.setattr(incremental_engine, "PG_DSN", "")

    with pytest.raises(RuntimeError):
        incremental_engine.recompute_stock("sz.000001", "5m")

    assert seen == [KL_TYPE.K_5M]

    # ---- 3) bsp_store.fetch_current_prices（SQL 里的 autype 由 helper 决定）----
    seen.clear()
    monkeypatch.setattr(bsp_store, "autype_for", _fake)
    sqls: list[tuple[str, list]] = []

    class _FakeStore:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            sqls.append((sql, list(params or [])))
            return []

    import ChanAnalyse.DataAPI.KLineStore as kstore

    monkeypatch.setattr(kstore, "KLineStore", _FakeStore)
    monkeypatch.setattr(kstore, "DEFAULT_DB_PATH", "unused.duckdb")
    monkeypatch.setattr("WebAPI.config.DUCKDB_PATH", "unused.duckdb")

    bsp_store.fetch_current_prices([("sz.000001", "5m")])

    assert seen == [KL_TYPE.K_5M]
    assert len(sqls) == 1
    sql, params = sqls[0]
    assert "HFQ" in params  # 实际过滤值来自 helper 的返回值
    assert "QFQ" not in params
