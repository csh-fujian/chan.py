"""LAN DuckDB 网关（WebAPI/lan_gateway.py）行为测试。

只使用临时库与临时端口，不触网、不连 PG、不碰默认库。
"""

from __future__ import annotations


import pickle

import pandas as pd
import requests


def _rpc(server, payload, token=None):
    headers = {}
    if token is None:
        token = server["token"]
    if token:
        headers["X-Chan-Lan-Token"] = token
    return requests.post(
        f"{server['url']}/rpc",
        data=pickle.dumps(payload),
        headers=headers,
        timeout=5,
    )


def _payload(sql, *, params=None, read_only=True, registers=None):
    return {
        "sql": sql,
        "params": params or [],
        "read_only": read_only,
        "registers": registers or {},
    }


def test_health_reports_service_and_token_required(gateway_server):
    resp = requests.get(f"{gateway_server['url']}/health", timeout=3)
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["service"] == "chan-lan-duckdb"
    assert body["token_required"] is True
    assert gateway_server["token"] not in resp.text


def test_rpc_rejects_missing_and_wrong_token(gateway_server):
    missing = _rpc(gateway_server, _payload("SELECT 1"), token="")
    assert missing.status_code == 401
    wrong = _rpc(gateway_server, _payload("SELECT 1"), token="bad-token")
    assert wrong.status_code == 401


def test_rpc_executes_select_with_register(gateway_server):
    created = _rpc(
        gateway_server,
        _payload(
            "CREATE TABLE IF NOT EXISTS t_gw "
            "(id INTEGER PRIMARY KEY, name VARCHAR, val DOUBLE)",
            read_only=False,
        ),
    )
    assert created.status_code == 200
    assert pickle.loads(created.content)["ok"] is True

    df = pd.DataFrame({"id": [1, 2], "name": ["a", None], "val": [1.5, float("nan")]})
    inserted = _rpc(
        gateway_server,
        _payload(
            "INSERT OR REPLACE INTO t_gw SELECT * FROM _df",
            read_only=False,
            registers={"_df": df},
        ),
    )
    assert pickle.loads(inserted.content)["ok"] is True

    selected = _rpc(
        gateway_server,
        _payload("SELECT id, name, val FROM t_gw ORDER BY id"),
    )
    out = pickle.loads(selected.content)
    assert out["ok"] is True
    assert out["columns"] == ["id", "name", "val"]
    assert [row[0] for row in out["rows"]] == [1, 2]
    assert out["rows"][0][1] == "a" and out["rows"][0][2] == 1.5
    assert out["rows"][1][1] is None and out["rows"][1][2] is None


def test_rpc_sql_error_returns_error_envelope(gateway_server):
    created = _rpc(
        gateway_server,
        _payload("CREATE TABLE IF NOT EXISTS t_ok (id INTEGER)", read_only=False),
    )
    assert pickle.loads(created.content)["ok"] is True
    resp = _rpc(gateway_server, _payload("SELECT * FROM missing_table_xyz"))
    out = pickle.loads(resp.content)
    assert out["ok"] is False
    assert out["error_type"]
    assert "missing_table_xyz" in out["error"]
