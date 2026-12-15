"""KLineStore（DuckDB 单文件原始 K 线存储）往返测试。

全部用例只写 ``tmp_path`` 下的临时库文件：不触网、不连 PG、不碰默认库
``Data/kl_store.duckdb``。覆盖写入-读回往返、同主键幂等覆盖、begin/end
闭区间与空 code 水位（缺失为 ``None``，不是 0），以及 ``source`` 列
（缺省为 NULL、提供时落库可读、旧 schema 库惰性补列）。
"""

from __future__ import annotations

import pandas as pd

from ChanAnalyse.DataAPI import KLineStore as kline_store_module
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

# query() 返回的完整列序：数据列 + 末尾的 source 来源列。
_EXPECTED_COLUMNS = [*_COLUMNS, "source"]

# 加入 source 之前的旧表结构：用于验证存量库的惰性迁移（ADD COLUMN IF NOT EXISTS）。
_LEGACY_SCHEMA = """
CREATE TABLE kline (
  code          VARCHAR,
  kl_type       VARCHAR,
  autype        VARCHAR,
  time_key      VARCHAR,
  open          DOUBLE,
  high          DOUBLE,
  low           DOUBLE,
  close         DOUBLE,
  volume        DOUBLE,
  turnover      DOUBLE,
  turnover_rate DOUBLE,
  PRIMARY KEY (code, kl_type, autype, time_key)
)
"""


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


def _make_legacy_db(db_path: str) -> None:
    """按加入 source 之前的旧表结构建库，并插入一行旧数据。"""
    import duckdb

    conn = duckdb.connect(db_path)
    try:
        conn.execute(_LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO kline VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                CODE, KL_TYPE, AUTYPE, "2024-01-02 00:00:00",
                10.9, 11.2, 10.7, 11.0, 1000.0, 10000.0, 0.5,
            ],
        )
    finally:
        conn.close()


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

    assert list(got.columns) == _EXPECTED_COLUMNS
    assert len(got) == 3
    assert list(got["time_key"]) == [
        "2024-01-02 00:00:00",
        "2024-01-03 00:00:00",
        "2024-01-04 00:00:00",
    ]
    # 未提供 source：整列为 NULL。
    assert got["source"].isna().all()
    expected = written.sort_values("time_key").reset_index(drop=True)
    pd.testing.assert_frame_equal(
        got[_COLUMNS].reset_index(drop=True), expected, check_dtype=False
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


def test_source_column_defaults_to_null_when_absent(tmp_db_path):
    """写入时不带 source：落库为 NULL，而非空串或占位串（缺失就是 None）。"""
    with KLineStore(tmp_db_path) as store:
        store.upsert(_frame([_bar("2024-01-02 00:00:00", 11.0)]))
        got = store.query(CODE, KL_TYPE, AUTYPE)

    assert "source" in got.columns
    assert got["source"].isna().all()
    # 确认不是 "" / "unknown" 之类的默认值。
    assert got["source"].tolist() == [None]


def test_source_column_persists_when_provided(tmp_db_path):
    """提供 source 时逐行落库可读；同表内多来源与缺省 NULL 可共存。"""
    rows = [
        {**_bar("2024-01-02 00:00:00", 11.0), "source": "mairui"},
        {**_bar("2024-01-03 00:00:00", 11.1), "source": "baostock"},
        {**_bar("2024-01-04 00:00:00", 11.2), "source": None},
    ]
    frame = pd.DataFrame(rows).reindex(columns=_EXPECTED_COLUMNS)

    with KLineStore(tmp_db_path) as store:
        store.upsert(frame)

    # 换只读实例重开，验证 source 确实落盘。
    with KLineStore(tmp_db_path, read_only=True) as store:
        got = store.query(CODE, KL_TYPE, AUTYPE)

    assert got["source"].tolist()[:2] == ["mairui", "baostock"]
    assert pd.isna(got["source"].iloc[2])


def test_existing_db_gets_column_via_lazy_ddl(tmp_db_path):
    """旧 schema（无 source）建库后，KLineStore 打开即惰性补列，旧数据仍可读。"""
    _make_legacy_db(tmp_db_path)

    # 默认（读写）打开：__init__ 的惰性 DDL 应把 source 列补上。
    with KLineStore(tmp_db_path) as store:
        # PRAGMA table_info 的列：cid, name, type, notnull, ...
        cols = [row[1] for row in store.execute("PRAGMA table_info('kline')")]
        got = store.query(CODE, KL_TYPE, AUTYPE)

    assert "source" in cols
    assert list(got.columns) == _EXPECTED_COLUMNS
    assert list(got["time_key"]) == ["2024-01-02 00:00:00"]
    assert got["close"].iloc[0] == 11.0
    # 旧行没有来源信息 → NULL。
    assert got["source"].isna().all()


def test_legacy_db_readable_via_read_only_path(tmp_db_path):
    """旧 schema 库走只读路径（无法 ALTER）也能读回：source 兜底为 NULL。"""
    _make_legacy_db(tmp_db_path)

    # 只读连接不能执行 ALTER，查询层必须自行降级，避免 Binder Error。
    with KLineStore(tmp_db_path, read_only=True) as store:
        got = store.query(CODE, KL_TYPE, AUTYPE)

    assert list(got.columns) == _EXPECTED_COLUMNS
    assert list(got["time_key"]) == ["2024-01-02 00:00:00"]
    assert got["close"].iloc[0] == 11.0
    assert got["source"].tolist() == [None]


def test_lazy_ddl_is_idempotent_across_write_opens(tmp_db_path):
    """连续两次写打开：建表 + ADD COLUMN IF NOT EXISTS 均不报错，数据仍可读。"""
    with KLineStore(tmp_db_path) as store:
        store.upsert(_frame([_bar("2024-01-02 00:00:00", 11.0)]))

    # 第二次写打开会再次执行 _TABLE_SCHEMA 与 _LAZY_DDL（幂等保证）。
    with KLineStore(tmp_db_path) as store:
        store.upsert(_frame([_bar("2024-01-03 00:00:00", 11.1)]))
        got = store.query(CODE, KL_TYPE, AUTYPE)

    assert len(got) == 2
    assert "source" in got.columns
    assert list(got["time_key"]) == [
        "2024-01-02 00:00:00",
        "2024-01-03 00:00:00",
    ]


def test_persistent_mode_reuses_shared_connection(tmp_path, monkeypatch):
    """批量灌数可选模式：同进程复用一条写连接，显式清理后可只读重开。"""
    monkeypatch.setattr(kline_store_module, "_PERSISTENT_MODE", True)
    kline_store_module.close_persistent_connections()
    db_path = str(tmp_path / "persistent.duckdb")
    try:
        with KLineStore(db_path) as store:
            store.upsert(_frame([_bar("2024-01-02 00:00:00", 11.0)]))
        with KLineStore(db_path) as store:
            store.upsert(_frame([_bar("2024-01-03 00:00:00", 11.1)]))
            got = store.query(CODE, KL_TYPE, AUTYPE)

        assert len(got) == 2
        assert len(kline_store_module._PERSISTENT_CONNS) == 1

        kline_store_module.close_persistent_connections()
        assert kline_store_module._PERSISTENT_CONNS == {}
        with KLineStore(db_path, read_only=True) as store:
            assert len(store.query(CODE, KL_TYPE, AUTYPE)) == 2
    finally:
        kline_store_module.close_persistent_connections()
