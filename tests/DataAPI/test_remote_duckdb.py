"""远程 DuckDB 连接代理（RemoteDuckDB）与 KLineStore/DuckStore 集成测试。

使用临时库与临时端口；客户端目标路径与网关实际库路径刻意分开，
以证明数据确实经由网关落到远端库、本地目标路径未被创建。
"""

from __future__ import annotations

import os

import pandas as pd
import pytest

from ChanAnalyse.DataAPI.DuckStore import DuckStore
from ChanAnalyse.DataAPI.KLineStore import KLineStore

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
    "source",
]


def _bar(time_key: str, close: float, source=None) -> dict:
    return {
        "code": "sz.000001",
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
        "source": source,
    }


def _enable_remote(monkeypatch, server, client_path: str) -> None:
    from WebAPI import lan_gateway

    monkeypatch.setenv("CHAN_DUCKDB_REMOTE_URL", server["url"])
    monkeypatch.setenv("CHAN_LAN_TOKEN", server["token"])
    monkeypatch.setenv("DUCKDB_PATH", client_path)
    # 网关实际服务的库与客户端目标路径分开：remote 落远端库，本地目标不创建。
    monkeypatch.setattr(lan_gateway, "_db_path", lambda: server["db_path"])


def _local_scalar(db_path: str, sql: str):
    conn = KLineStore._connect_local(db_path, read_only=True)
    try:
        row = conn.execute(sql).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_klinestore_remote_roundtrip_lands_in_gateway_db(
    gateway_server, tmp_path, monkeypatch
):
    from ChanAnalyse.DataAPI import RemoteDuckDB

    client_path = str(tmp_path / "client_target.duckdb")
    _enable_remote(monkeypatch, gateway_server, client_path)
    assert RemoteDuckDB.is_remote_for(client_path) is True
    assert KLineStore.path_available(client_path) is True

    conn = KLineStore._connect(client_path, read_only=False)
    assert isinstance(conn, RemoteDuckDB.RemoteDuckDBConnection)
    conn.close()

    rows = [
        _bar("2026-12-16 00:00:00", 10.0, source="mairui"),
        _bar("2026-12-17 00:00:00", 10.5),
    ]
    with KLineStore(client_path) as store:
        assert store.upsert(pd.DataFrame(rows).reindex(columns=_COLUMNS)) == 2
        df = store.query("sz.000001", "K_DAY", "QFQ")
        assert len(df) == 2
        assert float(df.iloc[-1]["close"]) == 10.5
        assert df.iloc[0]["source"] == "mairui"
        assert store.max_time_key("sz.000001", "K_DAY", "QFQ") == (
            "2026-12-17 00:00:00"
        )

    assert not os.path.exists(client_path)
    assert _local_scalar(gateway_server["db_path"], "SELECT count(*) FROM kline") == 2


def test_duckstore_remote_upsert_and_query(gateway_server, tmp_path, monkeypatch):
    client_path = str(tmp_path / "client_target.duckdb")
    _enable_remote(monkeypatch, gateway_server, client_path)

    df = pd.DataFrame(
        {
            "trade_date": ["2026-12-17"],
            "limit_up_count": [5],
            "broken_rate": [None],
            "source": ["test"],
        }
    )
    with DuckStore(client_path) as store:
        assert store.upsert("market_daily", df) == 1
        out = store.query("market_daily", where={"trade_date": "2026-12-17"})
        assert len(out) == 1
        assert int(out.iloc[0]["limit_up_count"]) == 5
        assert pd.isna(out.iloc[0]["broken_rate"])

    assert not os.path.exists(client_path)
    assert (
        _local_scalar(gateway_server["db_path"], "SELECT count(*) FROM market_daily")
        == 1
    )


def test_non_target_path_stays_local_when_remote_enabled(
    gateway_server, tmp_path, monkeypatch
):
    client_path = str(tmp_path / "client_target.duckdb")
    _enable_remote(monkeypatch, gateway_server, client_path)
    other_path = str(tmp_path / "other.duckdb")
    assert KLineStore.path_available(other_path) is False

    with KLineStore(other_path) as store:
        store.upsert(pd.DataFrame([_bar("2026-12-17 00:00:00", 9.0)]).reindex(columns=_COLUMNS))

    assert os.path.exists(other_path)
    assert _local_scalar(other_path, "SELECT count(*) FROM kline") == 1
    assert not os.path.exists(gateway_server["db_path"])


def test_remote_error_propagates(gateway_server, tmp_path, monkeypatch):
    from ChanAnalyse.DataAPI.RemoteDuckDB import RemoteDuckDBError

    client_path = str(tmp_path / "client_target.duckdb")
    _enable_remote(monkeypatch, gateway_server, client_path)

    with KLineStore(client_path) as store:
        with pytest.raises(RemoteDuckDBError) as exc_info:
            store.execute("SELECT * FROM no_such_table_abc")
        assert "no_such_table_abc" in str(exc_info.value)

    monkeypatch.setenv("CHAN_DUCKDB_REMOTE_URL", "http://127.0.0.1:1")
    with KLineStore(client_path, read_only=True) as store:
        with pytest.raises(RemoteDuckDBError):
            store.max_time_key("sz.000001", "K_DAY", "QFQ")


def test_path_available_remote_and_local(gateway_server, tmp_path, monkeypatch):
    client_path = str(tmp_path / "client_target.duckdb")
    other_path = str(tmp_path / "other.duckdb")
    assert KLineStore.path_available(client_path) is False

    _enable_remote(monkeypatch, gateway_server, client_path)
    assert KLineStore.path_available(client_path) is True
    assert KLineStore.path_available(other_path) is False

    monkeypatch.delenv("CHAN_DUCKDB_REMOTE_URL")
    assert KLineStore.path_available(client_path) is False


def test_local_mode_unchanged(tmp_db_path):
    with KLineStore(tmp_db_path) as store:
        assert store.upsert(pd.DataFrame([_bar("2026-12-17 00:00:00", 8.0)]).reindex(columns=_COLUMNS)) == 1
        df = store.query("sz.000001", "K_DAY", "QFQ")
        assert len(df) == 1 and float(df.iloc[0]["close"]) == 8.0
    assert os.path.exists(tmp_db_path)


def test_relative_default_path_matches_target_from_any_cwd(monkeypatch, tmp_path):
    """相对 DEFAULT_DB_PATH 按仓库根解析：从子目录运行也必须走远程。

    否则从 Script/ 等子目录跑脚本时会匹配不上目标库，静默落回本地库
    （正是设计要避免的「假装远程」）。
    """
    from ChanAnalyse.DataAPI import RemoteDuckDB
    from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH

    monkeypatch.delenv("DUCKDB_PATH", raising=False)
    monkeypatch.setenv("CHAN_DUCKDB_REMOTE_URL", "http://192.168.1.50:8012")
    monkeypatch.chdir(tmp_path)

    assert RemoteDuckDB.is_remote_for(DEFAULT_DB_PATH) is True
    assert RemoteDuckDB.is_remote_for(os.path.join("Data", "kl_store.duckdb")) is True
    # 非目标路径仍然留在本地（测试临时库 / 自定义 --db-path 不受影响）
    assert RemoteDuckDB.is_remote_for("other.duckdb") is False
    assert RemoteDuckDB.is_remote_for(str(tmp_path / "t.duckdb")) is False


def test_execute_after_close_raises():
    """关闭后再执行要报错（与本地 duckdb 一致），而不是静默再发一次 RPC。"""
    from ChanAnalyse.DataAPI.RemoteDuckDB import (
        RemoteDuckDBConnection,
        RemoteDuckDBError,
    )

    conn = RemoteDuckDBConnection("http://127.0.0.1:1", read_only=True, token="x")
    conn.close()
    with pytest.raises(RemoteDuckDBError):
        conn.execute("SELECT 1")


def test_probe_duckdb_succeeds_on_gateway_without_db_file(gateway_server):
    """Mac 尚未灌数（DuckDB 文件还不存在）时探测也要通过：只读失败后转写连接建库。"""
    import os

    from WebAPI.lan_client import probe_duckdb

    assert not os.path.exists(gateway_server["db_path"])
    probe_duckdb(gateway_server["url"], token=gateway_server["token"], timeout=5.0)
    assert os.path.exists(gateway_server["db_path"])
