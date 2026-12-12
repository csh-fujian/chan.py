"""`_get_latest_close_from_duckdb` 最新收盘读取测试。

只写 ``tmp_path`` 下的临时 DuckDB 文件：不触网、不连 PG、不碰默认库
``Data/kl_store.duckdb``。覆盖「每 code 取最近两根日线」与「无数据 code 不返回」。
"""

from __future__ import annotations

import pandas as pd

from ChanAnalyse.DataAPI.KLineStore import KLineStore
from WebAPI import stock_store

CODE_A = "sz.000001"
CODE_B = "sh.600000"

# 写入列顺序（与 KLineStore._COLUMNS 约定一致，按字面固定以便列序变化被测试发现）。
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


def _bar(code: str, time_key: str, close: float) -> dict:
    """构造一根日线（其余字段由 close 派生）。"""
    return {
        "code": code,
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
    """把 K 线写入临时库；with 退出即关连接，避免后续只读连接撞文件锁。"""
    with KLineStore(db_path) as store:
        store.upsert(pd.DataFrame(rows).reindex(columns=_COLUMNS))


def test_latest_close_returns_last_two_bars_per_code(tmp_db_path, monkeypatch):
    """每只股票各取最近两根日线：收盘价取最新一根，涨跌幅用倒数第二根计算。"""
    _seed(
        tmp_db_path,
        [
            _bar(CODE_A, "2024-01-01 00:00:00", 10.0),
            _bar(CODE_A, "2024-01-02 00:00:00", 11.0),
            _bar(CODE_A, "2024-01-03 00:00:00", 12.0),
            _bar(CODE_B, "2024-01-01 00:00:00", 20.0),
            _bar(CODE_B, "2024-01-02 00:00:00", 22.0),
        ],
    )
    monkeypatch.setattr(stock_store, "DUCKDB_PATH", tmp_db_path)

    result = stock_store._get_latest_close_from_duckdb([CODE_A, CODE_B])

    assert result[CODE_A]["close"] == 12.0
    assert result[CODE_A]["change_pct"] == round((12.0 - 11.0) / 11.0 * 100, 2)
    assert result[CODE_B]["close"] == 22.0
    assert result[CODE_B]["change_pct"] == round((22.0 - 20.0) / 20.0 * 100, 2)


def test_latest_close_ignores_codes_without_data(tmp_db_path, monkeypatch):
    """请求里有、库里没有的 code 不出现在结果中（缺失不伪造为 0）。"""
    _seed(
        tmp_db_path,
        [
            _bar(CODE_A, "2024-01-01 00:00:00", 10.0),
            _bar(CODE_A, "2024-01-02 00:00:00", 11.0),
        ],
    )
    monkeypatch.setattr(stock_store, "DUCKDB_PATH", tmp_db_path)

    result = stock_store._get_latest_close_from_duckdb([CODE_A, CODE_B])

    assert set(result) == {CODE_A}


def test_latest_close_empty_codes_returns_empty_dict():
    """空 code 列表直接返回空字典。"""
    assert stock_store._get_latest_close_from_duckdb([]) == {}
