"""KLineStore（DuckDB 单文件原始 K 线存储）往返测试。

全部用例只写 ``tmp_path`` 下的临时库文件：不触网、不连 PG、不碰默认库
``Data/kl_store.duckdb``。覆盖写入-读回往返、同主键幂等覆盖、begin/end
闭区间与空 code 水位（缺失为 ``None``，不是 0）。
"""

from __future__ import annotations

import pandas as pd

from ChanAnalyse.DataAPI.KLineStore import KLineStore

CODE = "sz.000001"
KL_TYPE = "K_DAY"
AUTYPE = "QFQ"

# 写入与读回的列顺序（与 KLineStore._COLUMNS 约定一致，此处按字面固定，
# 以便列序被改动时测试能发现）。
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


def _bar(time_key: str, close: float) -> dict:
    """构造一根 K 线（其余字段由 close 派生，便于按 close 断言覆盖效果）。"""
    return {
        "code": CODE,
        "kl_type": KL_TYPE,
        "autype": AUTYPE,
        "time_key": time_key,
        "open": close - 0.1,
        "high": close + 0.2,
        "low": close - 0.3,
        "close": close,
        "volume": 1000.0,
        "turnover": 10000.0,
        "turnover_rate": 0.5,
    }


def _frame(rows: list[dict]) -> pd.DataFrame:
    """按约定列序构造写入用 DataFrame。"""
    return pd.DataFrame(rows).reindex(columns=_COLUMNS)


def test_upsert_then_query_roundtrip(tmp_db_path):
    """写入后重新打开库读回：行数、内容与 time_key 升序均一致。"""
    # 故意乱序写入，验证读回按 time_key 升序而非写入顺序。
    written = _frame(
        [
            _bar("2024-01-03 00:00:00", 11.3),
            _bar("2024-01-02 00:00:00", 11.2),
            _bar("2024-01-04 00:00:00", 11.4),
        ]
    )

    with KLineStore(tmp_db_path) as store:
        assert store.upsert(written) == 3

    # 换一个只读实例重开，验证数据确实落盘而非只在写入连接内可见。
    with KLineStore(tmp_db_path, read_only=True) as store:
        got = store.query(CODE, KL_TYPE, AUTYPE)

    assert list(got.columns) == _COLUMNS
    assert len(got) == 3
    assert list(got["time_key"]) == [
        "2024-01-02 00:00:00",
        "2024-01-03 00:00:00",
        "2024-01-04 00:00:00",
    ]
    expected = written.sort_values("time_key").reset_index(drop=True)
    pd.testing.assert_frame_equal(
        got.reset_index(drop=True), expected, check_dtype=False
    )


def test_upsert_is_idempotent_on_same_primary_key(tmp_db_path):
    """同主键写两次：行数不增加，值被后一次写入覆盖。"""
    keys = ["2024-01-02 00:00:00", "2024-01-03 00:00:00"]

    with KLineStore(tmp_db_path) as store:
        store.upsert(_frame([_bar(k, 11.0) for k in keys]))
        store.upsert(_frame([_bar(k, 22.0) for k in keys]))

        got = store.query(CODE, KL_TYPE, AUTYPE)

    assert len(got) == 2
    assert list(got["time_key"]) == keys
    assert list(got["close"]) == [22.0, 22.0]


def test_query_respects_begin_end_inclusive(tmp_db_path):
    """begin/end 两端都含（闭区间）。"""
    keys = [f"2024-01-0{d} 00:00:00" for d in range(1, 6)]

    with KLineStore(tmp_db_path) as store:
        store.upsert(_frame([_bar(k, 11.0) for k in keys]))

        got = store.query(CODE, KL_TYPE, AUTYPE, begin="2024-01-02", end="2024-01-04")

    assert list(got["time_key"]) == [
        "2024-01-02 00:00:00",
        "2024-01-03 00:00:00",
        "2024-01-04 00:00:00",
    ]


def test_max_time_key_returns_none_for_empty_code(tmp_db_path):
    """库里有别的 code 的数据时，无数据的 code 水位仍是 None（不是 0/空串）。"""
    with KLineStore(tmp_db_path) as store:
        store.upsert(_frame([_bar("2024-01-02 00:00:00", 11.0)]))

        assert store.max_time_key("sz.999999", "K_DAY", "QFQ") is None
