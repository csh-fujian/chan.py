"""因子读取与计算契约（DuckDB 临时库，不依赖生产行情）。"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import pytest

from WebAPI.screening import factors


def _insert_bars(conn, code: str, start: datetime, count: int) -> None:
    rows = []
    for i in range(count):
        close = 10.0 + i
        rows.append(
            (
                code,
                "K_DAY",
                "QFQ",
                (start + timedelta(days=i)).strftime("%Y-%m-%d %H:%M:%S"),
                close - 0.2,
                close + 0.3,
                close - 0.4,
                close,
                100.0 + i,
                1_000_000.0 + i,
                1.0,
            )
        )
    conn.executemany("INSERT INTO kline VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)


def _make_db(tmp_path, monkeypatch):
    """生产库的 ``time_key`` 是 VARCHAR，这里按生产 schema 建表。"""
    duckdb = pytest.importorskip("duckdb")
    db_path = tmp_path / "kl.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE kline (
                code VARCHAR, kl_type VARCHAR, autype VARCHAR, time_key VARCHAR,
                open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
                volume DOUBLE, turnover DOUBLE, turnover_rate DOUBLE
            )
            """
        )
    finally:
        conn.close()
    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", str(db_path))
    return str(db_path)


def test_load_bars_groups_two_codes_in_ascending_order(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path, monkeypatch)
    duckdb = pytest.importorskip("duckdb")
    conn = duckdb.connect(db_path)
    try:
        # 倒序写入，验证 SQL 的 ORDER BY 而不是插入顺序。
        for i in reversed(range(30)):
            close = 20.0 + i
            conn.execute(
                "INSERT INTO kline VALUES (?, 'K_DAY', 'QFQ', ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    "sz.000001",
                    (datetime(2026, 1, 1) + timedelta(days=i)).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    close - 0.2,
                    close + 0.3,
                    close - 0.4,
                    close,
                    100.0,
                    1_000_000.0,
                    1.0,
                ],
            )
        _insert_bars(conn, "sh.600000", datetime(2026, 1, 1), 30)
        # 干扰行：分钟线、后复权、未请求的代码。
        conn.execute(
            "INSERT INTO kline VALUES "
            "('sh.600000', 'K_60M', 'QFQ', '2026-01-30 10:30:00', 1,1,1,1,1,1,1)"
        )
        conn.execute(
            "INSERT INTO kline VALUES "
            "('sh.600000', 'K_DAY', 'HFQ', '2026-01-30 00:00:00', 1,1,1,1,1,1,1)"
        )
        _insert_bars(conn, "sz.300001", datetime(2026, 1, 1), 30)
    finally:
        conn.close()

    bars = factors.load_bars(["sz.000001", "sh.600000", "sz.999999"], days=60)

    assert set(bars) == {"sz.000001", "sh.600000"}
    assert len(bars["sz.000001"]) == 30
    assert [b["date"] for b in bars["sz.000001"]] == sorted(
        b["date"] for b in bars["sz.000001"]
    )
    assert bars["sz.000001"][-1]["date"] == "2026-01-30"
    assert bars["sz.000001"][-1]["close"] == pytest.approx(20.0 + 29)
    assert bars["sz.000001"][-1]["turnover"] == pytest.approx(1_000_000.0)
    # K_60M / HFQ 干扰行没有混入日线序列。
    assert len(bars["sh.600000"]) == 30


def test_load_bars_keeps_only_recent_days(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path, monkeypatch)
    duckdb = pytest.importorskip("duckdb")
    conn = duckdb.connect(db_path)
    try:
        _insert_bars(conn, "sz.000001", datetime(2026, 1, 1), 30)
    finally:
        conn.close()

    bars = factors.load_bars(["sz.000001"], days=10)

    assert len(bars["sz.000001"]) == 10
    assert bars["sz.000001"][-1]["date"] == "2026-01-30"
    assert bars["sz.000001"][0]["date"] == "2026-01-21"


def test_load_bars_uses_a_single_parameterized_query(monkeypatch):
    calls: list[tuple[str, list]] = []

    class _FakeStore:
        """替代只读 kline store：记录 SQL/参数并返回空行。"""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            calls.append((sql, list(params or [])))
            return []

    # 读取已收敛到 kl_reader：SQL 形状断言也移到 kl_reader 的 store 注入点。
    from WebAPI.signals import kl_reader

    monkeypatch.setattr(kl_reader, "_store", lambda: _FakeStore())

    assert factors.load_bars(["a", "b", "c"]) == {}
    assert len(calls) == 1
    sql, params = calls[0]
    assert "code IN (" in sql
    assert params[:3] == ["a", "b", "c"]
    assert "kl_type = 'K_DAY'" in sql
    assert "autype = 'QFQ'" in sql
    assert "time_key >=" not in sql
    assert "TRY_CAST(time_key AS TIMESTAMP) >=" in sql
    assert "ORDER BY code, TRY_CAST(time_key AS TIMESTAMP)" in sql


def test_load_bars_supports_varchar_time_key(tmp_path, monkeypatch):
    """生产库 time_key 是 VARCHAR；临时库曾用 TIMESTAMP，两者都要能读。"""
    duckdb = pytest.importorskip("duckdb")
    db_path = tmp_path / "kl_varchar.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE kline (
                code VARCHAR, kl_type VARCHAR, autype VARCHAR, time_key VARCHAR,
                open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
                volume DOUBLE, turnover DOUBLE, turnover_rate DOUBLE
            )
            """
        )
        rows = [
            (
                "sz.000001",
                f"2026-01-{day:02d} 00:00:00",
                10.0,
                10.3,
                9.8,
                10.0 + day,
                100.0,
                1_000_000.0,
                1.0,
            )
            for day in (1, 2, 3)
        ]
        conn.executemany(
            "INSERT INTO kline VALUES "
            "(?, 'K_DAY', 'QFQ', ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    finally:
        conn.close()

    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", str(db_path))

    bars = factors.load_bars(["sz.000001"], days=60)

    assert [bar["date"] for bar in bars["sz.000001"]] == [
        "2026-01-01",
        "2026-01-02",
        "2026-01-03",
    ]
    assert bars["sz.000001"][-1]["close"] == pytest.approx(13.0)


def test_load_bars_supports_timestamp_time_key(tmp_path, monkeypatch):
    """兼容历史 TIMESTAMP schema（TRY_CAST 两侧都成立）。"""
    duckdb = pytest.importorskip("duckdb")
    db_path = tmp_path / "kl_timestamp.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE kline (
                code VARCHAR, kl_type VARCHAR, autype VARCHAR, time_key TIMESTAMP,
                open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
                volume DOUBLE, turnover DOUBLE, turnover_rate DOUBLE
            )
            """
        )
        _insert_bars(conn, "sz.000001", datetime(2026, 1, 1), 3)
    finally:
        conn.close()

    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", str(db_path))

    bars = factors.load_bars(["sz.000001"], days=60)

    assert [bar["date"] for bar in bars["sz.000001"]] == [
        "2026-01-01",
        "2026-01-02",
        "2026-01-03",
    ]


def test_load_bars_returns_empty_dict_on_duckdb_error(monkeypatch, caplog):
    def _boom():
        raise RuntimeError("db locked")

    # 读取已收敛到 kl_reader：错误注入点也随之改为 kl_reader 的 store 工厂。
    from WebAPI.signals import kl_reader

    monkeypatch.setattr(kl_reader, "_store", _boom)
    with caplog.at_level(logging.WARNING, logger=kl_reader.log.name):
        assert factors.load_bars(["sz.000001"]) == {}

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    # 日志要带异常消息（不只是类名），便于定位真实库问题。
    assert "db locked" in warnings[0].getMessage()
    assert "RuntimeError" in warnings[0].getMessage()


def test_load_bars_missing_fields_stay_none(tmp_path, monkeypatch):
    """缺失的高/成交量/成交额保持 None，不伪装成 0.0。"""
    db_path = _make_db(tmp_path, monkeypatch)
    duckdb = pytest.importorskip("duckdb")
    conn = duckdb.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO kline VALUES "
            "('sz.000001', 'K_DAY', 'QFQ', '2026-01-02 00:00:00', "
            "10.0, NULL, 9.8, 10.0, NULL, NULL, NULL)"
        )
    finally:
        conn.close()

    bar = factors.load_bars(["sz.000001"], days=60)["sz.000001"][-1]

    assert bar["high"] is None
    assert bar["volume"] is None
    assert bar["turnover"] is None
    assert bar["turnover_rate"] is None
    assert bar["close"] == pytest.approx(10.0)


def test_load_bars_empty_codes_short_circuits(monkeypatch):
    def _unexpected():
        raise AssertionError("空代码不应连接 DuckDB")

    monkeypatch.setattr(factors, "_connect", _unexpected)
    assert factors.load_bars([]) == {}


def test_compute_ma():
    assert factors.compute_ma([1, 2, 3, 4, 5], 3) == pytest.approx(4.0)
    assert factors.compute_ma([1, 2, 3, 4, 5], 5) == pytest.approx(3.0)
    assert factors.compute_ma([1, 2], 3) is None
    assert factors.compute_ma([], 1) is None


def test_compute_volume_ratio():
    # 今日 200 / 前 5 日均量 100 = 2.0
    assert factors.compute_volume_ratio([100, 100, 100, 100, 100, 200]) == pytest.approx(2.0)
    assert factors.compute_volume_ratio([100, 100, 100, 100, 100]) is None
    assert factors.compute_volume_ratio([0, 0, 0, 0, 0, 200]) is None


def _breakout_bars() -> list[dict]:
    bars = []
    for i in range(20):
        bars.append(
            {
                "date": f"2026-01-{i + 1:02d}",
                "open": 10.0,
                "high": 10.0,
                "low": 9.8,
                "close": 10.0,
                "volume": 100.0,
            }
        )
    bars.append(
        {
            "date": "2026-01-21",
            "open": 10.1,
            "high": 11.0,
            "low": 10.0,
            "close": 10.5,
            "volume": 200.0,
        }
    )
    return bars


def test_breakout_flags_hand_computed():
    flags = factors.breakout_flags(_breakout_bars())

    assert flags["high_20"] == pytest.approx(10.0)
    assert flags["vol_ratio_5"] == pytest.approx(2.0)
    assert flags["change_pct"] == pytest.approx(5.0)


def test_breakout_flags_insufficient_bars():
    flags = factors.breakout_flags(_breakout_bars()[:1])
    assert flags["high_20"] is None
    assert flags["vol_ratio_5"] is None
    assert flags["change_pct"] is None
