"""只读 DuckDB 读取路径的锁冲突重试测试。

灌数进程持有 DuckDB 文件锁期间，只读连接同样打不开文件。四个读取入口
（缓存失效键 / 信号日线 / 灌数状态 / 监控实时价）必须复用 ``KLineStore``
的「见锁自旋」而不是裸 ``duckdb.connect`` —— 否则首次连接直接抛错，
缓存失效键读失败会让接口返回旧数据。

用例用 monkeypatch 让第一次 ``duckdb.connect`` 抛 Windows 中文锁冲突文案，
断言第二次连接成功；另覆盖库文件缺失时失败开放返回 0/空。
只写 ``tmp_path`` 临时库：不触网、不连 PG、不碰默认库 ``Data/kl_store.duckdb``。
"""

from __future__ import annotations

import asyncio

import pandas as pd

from ChanAnalyse.Common.CEnum import KL_TYPE
from ChanAnalyse.DataAPI.KLineStore import KLineStore
from WebAPI import chan_service, config, monitor_store
from WebAPI.routers import stocks as stocks_router
from WebAPI.signals import kl_reader

CODE = "sz.000001"

# 写入列顺序固定（与 KLineStore._COLUMNS 一致，按字面写以便列序变化被发现）。
_COLUMNS = [
    "code",
    "kl_type",
    "autype",
    "time_key",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "turnover",
    "turnover_rate",
]

# DuckDB 在 Windows 上的真实锁冲突文案（KLineStore._LOCK_ERROR_PATTERNS 覆盖）。
_LOCK_ERROR = (
    'IO Error: Cannot open file "E:\\Data\\kl_store.duckdb": '
    "另一个程序正在使用此文件，进程无法访问。"
)


def _bar(time_key: str, close: float) -> dict:
    return {
        "code": CODE,
        "kl_type": "K_DAY",
        "autype": "QFQ",
        "time_key": time_key,
        "open": close - 0.1,
        "high": close + 0.2,
        "low": close - 0.3,
        "close": close,
        "volume": 1000.0,
        "turnover": 10000.0,
        "turnover_rate": 0.5,
    }


def _seed(db_path: str, rows: list[dict]) -> None:
    """写临时库；with 退出即关连接，避免后续只读连接撞文件锁。"""
    with KLineStore(db_path) as store:
        store.upsert(pd.DataFrame(rows).reindex(columns=_COLUMNS))


def _fail_first_connect(monkeypatch) -> dict:
    """让第一次 duckdb.connect 抛锁冲突、其后放行；返回调用计数。"""
    from ChanAnalyse.DataAPI import KLineStore as kls

    real_connect = kls.duckdb.connect
    state = {"calls": 0}

    def flaky_connect(*args, **kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            raise RuntimeError(_LOCK_ERROR)
        return real_connect(*args, **kwargs)

    # 自旋间隔置 0：重试语义不变，测试不必真的等 0.2s。
    monkeypatch.setattr(kls, "LOCK_RETRY_INTERVAL", 0)
    monkeypatch.setattr(kls.duckdb, "connect", flaky_connect)
    return state


def test_query_kline_meta_retries_on_lock_conflict(tmp_db_path, monkeypatch):
    """缓存失效键：首次连接撞锁后自旋重试，第二次成功读到行数与水位。"""
    _seed(
        tmp_db_path,
        [_bar("2024-01-01 00:00:00", 10.0), _bar("2024-01-02 00:00:00", 11.0)],
    )
    monkeypatch.setattr(chan_service, "_duckdb_path", lambda: tmp_db_path)
    state = _fail_first_connect(monkeypatch)

    n, latest = chan_service._query_kline_meta(CODE, KL_TYPE.K_DAY)

    assert (n, latest) == (2, "2024-01-02 00:00:00")
    assert state["calls"] == 2


def test_daily_bars_retries_on_lock_conflict(tmp_db_path, monkeypatch):
    """信号日线：首次连接撞锁后自旋重试，第二次成功返回升序日线。"""
    _seed(
        tmp_db_path,
        [_bar("2024-01-01 00:00:00", 10.0), _bar("2024-01-02 00:00:00", 11.0)],
    )
    monkeypatch.setattr(config, "DUCKDB_PATH", tmp_db_path)
    state = _fail_first_connect(monkeypatch)

    bars = kl_reader.daily_bars(CODE)

    assert [bar["date"] for bar in bars] == ["2024-01-01", "2024-01-02"]
    assert bars[-1]["close"] == 11.0
    assert state["calls"] == 2


def test_stocks_status_retries_on_lock_conflict(tmp_db_path, monkeypatch):
    """灌数状态（聚合 SQL）：首次连接撞锁后重试，统计值不被降级为 0。"""
    _seed(
        tmp_db_path,
        [_bar("2024-01-01 00:00:00", 10.0), _bar("2024-01-02 00:00:00", 11.0)],
    )
    monkeypatch.setattr(config, "DUCKDB_PATH", tmp_db_path)
    state = _fail_first_connect(monkeypatch)

    payload = asyncio.run(stocks_router.stocks_status())

    assert payload == {
        "total_stocks": 1,
        "total_bars": 2,
        "last_update": "2024-01-02 00:00:00",
    }
    assert state["calls"] == 2


def test_latest_daily_close_retries_on_lock_conflict(tmp_db_path, monkeypatch):
    """监控实时价：首次连接撞锁后重试，取到最新收盘而非 None。"""
    _seed(
        tmp_db_path,
        [_bar("2024-01-01 00:00:00", 10.0), _bar("2024-01-02 00:00:00", 11.0)],
    )
    monkeypatch.setattr(config, "DUCKDB_PATH", tmp_db_path)
    state = _fail_first_connect(monkeypatch)

    assert monitor_store._latest_daily_close(CODE) == 11.0
    assert state["calls"] == 2


def test_query_kline_meta_returns_zero_when_db_missing(tmp_path, monkeypatch):
    """库文件不存在：失败开放返回 (0, None)，不抛异常。"""
    missing = str(tmp_path / "missing.duckdb")
    monkeypatch.setattr(chan_service, "_duckdb_path", lambda: missing)

    assert chan_service._query_kline_meta(CODE, KL_TYPE.K_DAY) == (0, None)


def test_daily_bars_returns_empty_when_db_missing(tmp_path, monkeypatch):
    """库文件不存在：信号日线返回空列表，不抛异常。"""
    monkeypatch.setattr(config, "DUCKDB_PATH", str(tmp_path / "missing.duckdb"))

    assert kl_reader.daily_bars(CODE) == []
