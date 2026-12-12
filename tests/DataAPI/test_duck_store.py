# -*- coding: utf-8 -*-
"""DuckStore（通用 DuckDB store）单元测试。

全部用例只写 ``tmp_path`` 下的临时库：不触网、不连 PG、不碰默认库
``Data/kl_store.duckdb``。

Phase 2 Task 2.2/2.3/2.4/2.6 已注册真实表；这里用
monkeypatch 注册演示表，避免依赖生产表结构：
``monkeypatch.setitem(DuckStore._TABLES, "t_demo", <DDL>)`` 注册演示表，
退出用例时由 monkeypatch 自动移除。这是本测试文件唯一对生产约定的偏离。
"""

from __future__ import annotations

import os

import pandas as pd
import pytest

from ChanAnalyse.DataAPI.DuckStore import DuckStore, _normalize_ddl, _parse_columns

_DEMO_COLUMNS = ["trade_date", "code", "amount"]

_DEMO_DDL = """
CREATE TABLE IF NOT EXISTS t_demo (
  trade_date VARCHAR,
  code       VARCHAR,
  amount     DOUBLE,
  PRIMARY KEY (trade_date, code)
)
"""

# 只用于「写模式建一个不含目标表的库」的侧表。
_SEED_DDL = """
CREATE TABLE IF NOT EXISTS t_seed (
  id VARCHAR,
  PRIMARY KEY (id)
)
"""

# DuckDB 在 Windows 上的真实锁冲突文案（KLineStore._LOCK_ERROR_PATTERNS 覆盖）。
_LOCK_ERROR = (
    'IO Error: Cannot open file "E:\\Data\\t.duckdb": '
    "另一个程序正在使用此文件，进程无法访问。"
)


def _register_demo(monkeypatch) -> None:
    """注册演示表 t_demo（monkeypatch 退出时自动移除）。"""
    monkeypatch.setitem(DuckStore._TABLES, "t_demo", _DEMO_DDL)


def _only_demo_tables(monkeypatch) -> None:
    """把白名单临时收窄为演示表。

    Phase 2 已注册生产表（market_daily 等），凡是断言「库里只有几张表」
    的用例都先调用本函数隔离，避免被生产表数量影响。
    """
    monkeypatch.setattr(
        DuckStore, "_TABLES", {"t_demo": _DEMO_DDL}
    )


def _frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows).reindex(columns=_DEMO_COLUMNS)


def test_ensure_tables_is_idempotent(tmp_db_path, monkeypatch):
    """连续两次 ensure_tables（含跨实例重开）不报错且只建一张表。"""
    _only_demo_tables(monkeypatch)

    with DuckStore(tmp_db_path) as store:
        store.ensure_tables()
        store.ensure_tables()

    # 换实例再跑一次，验证 IF NOT EXISTS 语义跨连接仍幂等。
    with DuckStore(tmp_db_path) as store:
        store.ensure_tables()
        tables = [row[0] for row in store.execute("SHOW TABLES")]

    assert tables == ["t_demo"]


def test_upsert_then_query_roundtrip(tmp_db_path, monkeypatch):
    """写入后重新以只读实例读回：行数、列序与内容一致。"""
    _register_demo(monkeypatch)
    written = _frame(
        [
            {"trade_date": "2026-12-10", "code": "000001", "amount": 1.0},
            {"trade_date": "2026-12-11", "code": "000001", "amount": 2.0},
            {"trade_date": "2026-12-12", "code": "000002", "amount": 3.0},
        ]
    )

    with DuckStore(tmp_db_path) as store:
        assert store.upsert("t_demo", written) == 3

    # 只读实例重开，验证数据确实落盘而非只在写入连接内可见。
    with DuckStore(tmp_db_path, read_only=True) as store:
        got = store.query("t_demo", order_by="trade_date")

    assert list(got.columns) == _DEMO_COLUMNS
    assert len(got) == 3
    assert list(got["trade_date"]) == [
        "2026-12-10",
        "2026-12-11",
        "2026-12-12",
    ]
    pd.testing.assert_frame_equal(
        got.reset_index(drop=True), written, check_dtype=False
    )


def test_upsert_is_idempotent_on_primary_key(tmp_db_path, monkeypatch):
    """同主键写两次：行数不增，值被后一次覆盖。"""
    _register_demo(monkeypatch)
    first = _frame(
        [
            {"trade_date": "2026-12-11", "code": "000001", "amount": 1.0},
            {"trade_date": "2026-12-12", "code": "000001", "amount": 2.0},
        ]
    )
    second = _frame(
        [
            {"trade_date": "2026-12-11", "code": "000001", "amount": 11.0},
            {"trade_date": "2026-12-12", "code": "000001", "amount": 22.0},
        ]
    )

    with DuckStore(tmp_db_path) as store:
        store.upsert("t_demo", first)
        assert store.upsert("t_demo", second) == 2
        got = store.query("t_demo", order_by="trade_date")

    assert len(got) == 2
    assert list(got["amount"]) == [11.0, 22.0]


def test_read_only_does_not_create_tables(tmp_db_path, monkeypatch):
    """写模式先建一个不含目标表的库；只读打开不建目标表，query 返回空。"""
    monkeypatch.setattr(DuckStore, "_TABLES", {"t_seed": _SEED_DDL})
    with DuckStore(tmp_db_path) as store:
        store.ensure_tables()

    monkeypatch.setattr(
        DuckStore, "_TABLES", {"t_seed": _SEED_DDL, "t_demo": _DEMO_DDL}
    )
    with DuckStore(tmp_db_path, read_only=True) as store:
        tables = [row[0] for row in store.execute("SHOW TABLES")]
        got = store.query("t_demo")

    assert tables == ["t_seed"]
    assert got.empty
    assert list(got.columns) == _DEMO_COLUMNS


def test_read_only_missing_table_returns_empty_dataframe(tmp_path, monkeypatch):
    """只读且库文件不存在：不建库、不抛异常，返回按 schema 给列的空 DataFrame。"""
    _register_demo(monkeypatch)
    missing = str(tmp_path / "missing.duckdb")

    with DuckStore(missing, read_only=True) as store:
        got = store.query("t_demo")
        rows = store.execute("SHOW TABLES")

    assert not os.path.exists(missing)
    assert rows == []
    assert got.empty
    assert list(got.columns) == _DEMO_COLUMNS


def test_unknown_table_name_rejected(tmp_db_path, monkeypatch):
    """白名单外的表名（含注入串）一律 ValueError，且不执行任何 SQL。"""
    _register_demo(monkeypatch)

    with DuckStore(tmp_db_path) as store:
        with pytest.raises(ValueError):
            store.upsert("kline; DROP TABLE x", _frame([]))
        with pytest.raises(ValueError):
            store.query("not_registered")

    # 库文件未被本次非法调用创建（写模式构造本身不建库）。
    assert not os.path.exists(tmp_db_path)


def test_lock_conflict_retries(monkeypatch, tmp_db_path):
    """首次 duckdb.connect 抛 Windows 中文锁冲突，自旋后第二次成功。"""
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

    with DuckStore(tmp_db_path) as store:
        assert store.execute("SELECT 1") == [(1,)]

    assert state["calls"] == 2


def test_where_and_order_by_use_whitelisted_columns(tmp_db_path, monkeypatch):
    """where/order_by 正常过滤排序；非白名单列名抛 ValueError。"""
    _register_demo(monkeypatch)
    rows = [
        {"trade_date": "2026-12-10", "code": "000001", "amount": 1.0},
        {"trade_date": "2026-12-11", "code": "000001", "amount": 2.0},
        {"trade_date": "2026-12-11", "code": "000002", "amount": 3.0},
    ]

    with DuckStore(tmp_db_path) as store:
        store.upsert("t_demo", _frame(rows))

        got = store.query(
            "t_demo",
            where={"code": "000001"},
            order_by="trade_date DESC, amount",
        )
        assert list(got["trade_date"]) == ["2026-12-11", "2026-12-10"]

        with pytest.raises(ValueError):
            store.query("t_demo", where={"not_a_column": 1})
        with pytest.raises(ValueError):
            store.query("t_demo", order_by="not_a_column")
        with pytest.raises(ValueError):
            store.query("t_demo", order_by="trade_date; DROP TABLE t_demo")
        with pytest.raises(ValueError):
            store.query("t_demo", order_by="trade_date SIDEWAYS")


def test_read_only_upsert_rejected(tmp_db_path, monkeypatch):
    """只读实例写入是编程错误：抛 RuntimeError，不静默丢数据。"""
    _register_demo(monkeypatch)
    with DuckStore(tmp_db_path) as store:
        store.ensure_tables()

    with DuckStore(tmp_db_path, read_only=True) as store:
        with pytest.raises(RuntimeError):
            store.upsert("t_demo", _frame([]))


# ---------------------------------------------------------------- schema 解析
# Task 2.2/2.3/2.4/2.6 用「裸列定义」注册真实表（不写 CREATE TABLE 前缀），
# 由 _normalize_ddl 包装。_parse_columns 必须两种写法都能解析出全部列，
# 否则 query 的 SELECT 列会退化成只含主键（Phase 2 实测踩过）。

_BARE_DDL = (
    "trade_date VARCHAR, code VARCHAR, amount DOUBLE, "
    "PRIMARY KEY (trade_date, code)"
)


def test_parse_columns_accepts_bare_column_definitions():
    """裸列定义：列序完整、表级 PRIMARY KEY 不混入列名。"""
    columns = _parse_columns(_BARE_DDL)
    assert columns == ["trade_date", "code", "amount"]


def test_parse_columns_bare_ddl_roundtrips_through_normalize():
    """裸列定义经 _normalize_ddl 包装后，两种解析路径结果一致。"""
    wrapped = _normalize_ddl("t_bare", _BARE_DDL)
    assert wrapped.startswith("CREATE TABLE IF NOT EXISTS")
    assert _parse_columns(wrapped) == _parse_columns(_BARE_DDL)


def test_every_registered_table_parses_all_columns(tmp_db_path):
    """生产注册的每张表都能解析出全部列，且不含约束关键字。

    这是一条防退化护栏：DDL 写错（漏逗号、主键写成列）会在这里红，
    而不是在采集脚本运行时表现为「整行读不出来」。
    """
    assert DuckStore._TABLES, "Phase 2 应已注册日频底座表"
    with DuckStore(tmp_db_path) as store:
        store.ensure_tables()
        for table, ddl in DuckStore._TABLES.items():
            columns = _parse_columns(ddl)
            assert columns, f"{table} 未解析出列"
            for word in ("PRIMARY", "KEY", "UNIQUE", "CHECK"):
                assert word not in columns, f"{table} 把约束混进了列名"

            # 建表后 DuckDB 的真实列序必须与解析结果一致（多一列少一列都红）。
            actual = [
                row[0]
                for row in store.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = ? ORDER BY ordinal_position",
                    [table],
                )
            ]
            assert actual == columns, f"{table} 解析列与真实列不一致"
