# -*- coding: utf-8 -*-
"""分钟级 autype=NONE / 日线及以上 QFQ 的口径测试。

背景：麦蕊分钟级只有不复权数据（``n``），日线及以上才有前复权（``f``）。
分钟线统一用 ``AUTYPE.NONE``，否则同一主键下会静默混入两种复权口径。

本文件不触网、不连 PG、不碰默认库 ``Data/kl_store.duckdb``：所有调用点
（chan_service / incremental_engine / bsp_store，以及策略侧 vol_breakout /
bsp_reader / wecom market_close）全部用 monkeypatch 的假实现断言
「经过 ``autype_for`` 且使用其返回值」。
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


# ----------------------------------------------------------------------
# Fix round 1：策略侧 4 处分钟级 QFQ 硬编码（vol_breakout / bsp_reader×2 /
# wecom market_close）。同样用 AUTYPE.HFQ 哨兵，写死 QFQ 即失败。
# ----------------------------------------------------------------------


class _FakeRecordingStore:
    """最小 KLineStore 替身：记录 execute/max_time_key 收到的参数。"""

    def __init__(self, rows=None, max_time_key=None):
        self._rows = rows if rows is not None else []
        self._max_time_key = max_time_key
        self.calls: list[tuple[str, list]] = []
        self.max_calls: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, list(params or [])))
        return self._rows

    def max_time_key(self, code, kl_type_db, autype_db):
        self.max_calls.append((code, kl_type_db, autype_db))
        return self._max_time_key


def _hfq_sentinel(seen: list[KL_TYPE]):
    def _fake(kl_type: KL_TYPE) -> AUTYPE:
        seen.append(kl_type)
        return AUTYPE.HFQ

    return _fake


def test_vol_breakout_30m_read_uses_helper(monkeypatch):
    """vol_breakout 读 30m K 线必须用 autype_for（分钟级 NONE）。"""
    from WebAPI.strategy_engines import vol_breakout

    seen: list[KL_TYPE] = []
    monkeypatch.setattr(vol_breakout, "autype_for", _hfq_sentinel(seen))
    store = _FakeRecordingStore()
    monkeypatch.setattr(vol_breakout, "KLineStore", lambda *a, **k: store)
    monkeypatch.setattr(vol_breakout, "DUCKDB_PATH", "unused.duckdb")
    monkeypatch.setattr(vol_breakout, "DEFAULT_DB_PATH", "unused.duckdb")

    assert vol_breakout._load_30m_kl("sz.000001") == []
    assert seen == [KL_TYPE.K_30M]
    assert "K_30M" in store.calls[0][0]
    assert store.calls[0][1] == ["sz.000001", "HFQ"]


def test_bsp_reader_ensure_kl_data_uses_helper(monkeypatch):
    """bsp_reader 的 30m 数据存在性检查/灌数必须用 autype_for（NONE）。"""
    from WebAPI.strategy_engines import bsp_reader

    seen: list[KL_TYPE] = []
    # bsp_reader 在函数内惰性 `from CEnum import autype_for`，故 patch 源模块属性
    monkeypatch.setattr("ChanAnalyse.Common.CEnum.autype_for", _hfq_sentinel(seen))
    store = _FakeRecordingStore(max_time_key="2026-12-01 10:00:00")
    import ChanAnalyse.DataAPI.KLineStore as kstore

    monkeypatch.setattr(kstore, "KLineStore", lambda *a, **k: store)
    monkeypatch.setattr(kstore, "DEFAULT_DB_PATH", "unused.duckdb")
    monkeypatch.setattr("WebAPI.config.DUCKDB_PATH", "unused.duckdb")

    assert bsp_reader._ensure_kl_data("sz.000001", "30m") is True
    assert seen == [KL_TYPE.K_30M]
    assert store.max_calls == [("sz.000001", "K_30M", "HFQ")]
    # 日线保持 QFQ
    seen.clear()
    store.max_calls.clear()
    bsp_reader._ensure_kl_data("sz.000001", "D")
    assert seen == [KL_TYPE.K_DAY]
    assert store.max_calls == [("sz.000001", "K_DAY", "HFQ")]


def test_bsp_reader_recompute_does_not_hardcode_autype(monkeypatch):
    """bsp_reader 补算走 recompute_stock 的按周期解析，不再显式传 "QFQ"。"""
    from WebAPI import stock_store
    from WebAPI.strategy_engines import bsp_reader
    import WebAPI.incremental_engine as ie

    monkeypatch.setattr(bsp_reader, "PG_DSN", "fake-dsn")
    monkeypatch.setattr(stock_store, "get_stock_name", lambda code: "测试股")
    monkeypatch.setattr(stock_store, "is_st_name", lambda name: False)
    monkeypatch.setattr(bsp_reader, "_has_rows", lambda code, period: False)
    monkeypatch.setattr(bsp_reader, "_ensure_kl_data", lambda code, period: True)

    row = {
        "bsp_date": "2026-12-01",
        "bsp_type": "1",
        "price": 10.0,
        "time_key": "2026-12-01 10:00:00",
        "is_sure": True,
    }
    queries = [[], [row]]
    monkeypatch.setattr(
        bsp_reader, "_query_bsp_buy_rows", lambda code, period: queries.pop(0)
    )
    calls: list[tuple] = []
    monkeypatch.setattr(
        ie, "recompute_stock", lambda *a, **k: calls.append((a, k)) or {"ok": True}
    )

    rows = bsp_reader.get_bsp_buy_points("sz.000001", "30m")

    assert rows == [row]
    # 只传 (code, period)，autype 交由 recompute_stock 解析——传 "QFQ" 会多出第三个位置参数
    assert calls == [(("sz.000001", "30m"), {})]


def test_market_close_fallback_uses_helper(monkeypatch, tmp_path):
    """wecom 收盘推送的 DuckDB 回退路径必须按级别取 autype（30m → NONE）。"""
    from WebAPI.wecom.pushers import market_close
    import WebAPI.chan_service as chan_service
    import duckdb

    seen: list[KL_TYPE] = []
    monkeypatch.setattr(market_close, "autype_for", _hfq_sentinel(seen))
    # 主路径返回 None，逼出 DuckDB 回退分支
    monkeypatch.setattr(
        chan_service, "kline_last_timestamp", lambda symbol, kl_type: None
    )
    db_file = tmp_path / "x.duckdb"
    db_file.write_bytes(b"")
    monkeypatch.setattr("WebAPI.config.DUCKDB_PATH", str(db_file))

    sqls: list[tuple[str, list]] = []

    class _FakeConn:
        def execute(self, sql, params=None):
            sqls.append((sql, list(params or [])))
            return self

        def fetchone(self):
            return ("2026-12-01 10:00:00",)

        def close(self):
            pass

    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: _FakeConn())

    ts = market_close._kline_last_timestamp("sz.000001", "K_30M")

    assert ts is not None
    assert seen == [KL_TYPE.K_30M]
    assert sqls[0][1] == ["sz.000001", "K_30M", "HFQ"]


# ----------------------------------------------------------------------
# Fix round 2：手动重算入口（payload 不带 autype → 按周期解析）
# ----------------------------------------------------------------------


def test_recompute_payload_resolves_autype_by_period(monkeypatch):
    """payload 不传 autype 时，分钟级重算必须落到 NONE、日线落到 QFQ。

    走真实端点函数：RecomputeRequest → recompute_endpoint → 后台任务参数 →
    _run_recompute → recompute_stock。此前 autype 默认 "QFQ" 且总上送，
    迁移后分钟级会查不到 QFQ 行而静默无效。
    """
    import asyncio

    from fastapi import BackgroundTasks

    import WebAPI.incremental_engine as ie
    from WebAPI.routers import chan_config

    calls: list[tuple] = []
    monkeypatch.setattr(
        ie,
        "recompute_stock",
        lambda *a, **k: calls.append((a, k)) or {"mode": "full", "bsp_rows": 0},
    )

    async def _invoke(payload):
        bg = BackgroundTasks()
        resp = await chan_config.recompute_endpoint(payload, bg, user={"u": 1})
        return resp, bg

    for period, expected in (("30m", "NONE"), ("5m", "NONE"), ("1d", "QFQ"), ("D", "QFQ")):
        calls.clear()
        payload = chan_config.RecomputeRequest(code="sz.000001", period=period)
        assert payload.autype is None  # 前端不再上送 autype
        resp, bg = asyncio.run(_invoke(payload))

        assert resp["accepted"] is True
        assert resp["autype"] == expected  # 响应回显生效口径

        # 执行登记的后台任务，断言真正传给 recompute_stock 的口径
        assert len(bg.tasks) == 1
        task = bg.tasks[0]
        task.func(*task.args, **task.kwargs)
        assert len(calls) == 1
        assert calls[0][1]["autype"] == expected

    # 显式传 autype 时尊重显式值（大小写归一）
    calls.clear()
    payload = chan_config.RecomputeRequest(code="sz.000001", period="30m", autype="qfq")
    resp, bg = asyncio.run(_invoke(payload))
    assert resp["autype"] == "QFQ"
    task = bg.tasks[0]
    task.func(*task.args, **task.kwargs)
    assert calls[0][1]["autype"] == "QFQ"


def test_fetch_current_prices_mixed_levels_group_by_autype(monkeypatch):
    """一页混有日线与 30m 时，按 autype 分组查询并把结果回填到各自 (code, period)。

    这是 `fetch_current_prices` 本次改动的核心场景：若实现误用单一 autype，
    30m（NONE）或日线（QFQ）必有一边读不到。
    """
    from WebAPI import bsp_store

    rows_by_autype = {
        "QFQ": [
            ("sz.000001", "K_DAY", 10.0, 1),
            ("sz.000001", "K_DAY", 9.5, 2),
        ],
        "NONE": [
            ("sh.600000", "K_30M", 20.0, 1),
            ("sh.600000", "K_30M", 19.0, 2),
        ],
    }
    sqls: list[tuple[str, list]] = []

    class _FakeStore:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            params = list(params or [])
            sqls.append((sql, params))
            # 末位参数即 autype；按口径返回对应分组的行（旧实现无此参数 → 查不到）
            return rows_by_autype.get(params[-1] if params else None, [])

    import ChanAnalyse.DataAPI.KLineStore as kstore

    monkeypatch.setattr(kstore, "KLineStore", _FakeStore)
    monkeypatch.setattr(kstore, "DEFAULT_DB_PATH", "unused.duckdb")
    monkeypatch.setattr("WebAPI.config.DUCKDB_PATH", "unused.duckdb")

    result = bsp_store.fetch_current_prices(
        [("sz.000001", "D"), ("sh.600000", "30m")]
    )

    assert result == {
        ("sz.000001", "D"): (10.0, 5.26),
        ("sh.600000", "30m"): (20.0, 5.26),
    }
    assert len(sqls) == 2
    # 每个分组只带该口径自己的 (code, kl_type)，autype 是最后一个参数
    by_autype = {params[-1]: params[:-1] for _, params in sqls}
    assert by_autype == {
        "QFQ": ["sz.000001", "K_DAY"],
        "NONE": ["sh.600000", "K_30M"],
    }

