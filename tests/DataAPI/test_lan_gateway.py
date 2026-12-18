"""LAN DuckDB 网关（WebAPI/lan_gateway.py）行为测试。

只使用临时库与临时端口，不触网、不连 PG、不碰默认库。
"""

from __future__ import annotations


import hashlib
import pickle
import threading
import time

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


def test_health_exposes_token_fingerprint_but_not_token(gateway_server):
    """客户端靠指纹确认对方持有同一 token；指纹不可逆，且不能等于 token 本身。"""
    body = requests.get(f"{gateway_server['url']}/health", timeout=3).json()
    expected = hashlib.sha256(gateway_server["token"].encode("utf-8")).hexdigest()[:12]
    assert body["token_fingerprint"] == expected
    assert body["rpc_enabled"] is True
    assert gateway_server["token"] not in str(body)


def test_rpc_rejects_non_ascii_token_with_401(gateway_server):
    """非 ASCII token 必须 401（str 版 hmac.compare_digest 会抛 TypeError → 500）。"""
    resp = _rpc(gateway_server, _payload("SELECT 1"), token="tök")
    assert resp.status_code == 401


def test_rpc_refused_when_no_token_configured(gateway_server, monkeypatch):
    """无 token 的 /rpc 等于把 pickle 反序列化暴露给整个局域网 → 默认必须 403。"""
    monkeypatch.delenv("CHAN_LAN_TOKEN", raising=False)
    body = requests.get(f"{gateway_server['url']}/health", timeout=3).json()
    assert body["token_required"] is False
    assert body["rpc_enabled"] is False

    refused = _rpc(gateway_server, _payload("SELECT 1"), token="")
    assert refused.status_code == 403

    # 显式放行（仅本机冒烟）后才恢复可用
    monkeypatch.setenv("CHAN_LAN_ALLOW_NO_TOKEN", "1")
    created = _rpc(
        gateway_server,
        _payload(
            "CREATE TABLE IF NOT EXISTS t_notoken (id INTEGER)", read_only=False
        ),
        token="",
    )
    assert created.status_code == 200
    assert pickle.loads(created.content)["ok"] is True

    allowed = _rpc(gateway_server, _payload("SELECT 1"), token="")
    assert allowed.status_code == 200
    assert pickle.loads(allowed.content)["ok"] is True


def test_slow_rpc_does_not_block_health(gateway_server):
    """长 RPC 期间 /health 与并发请求必须仍能被服务（不能独占事件循环）。"""
    created = _rpc(
        gateway_server,
        _payload("CREATE TABLE IF NOT EXISTS t_slow (id INTEGER)", read_only=False),
    )
    assert pickle.loads(created.content)["ok"] is True

    result: dict = {}

    def slow():
        started = time.monotonic()
        resp = requests.post(
            f"{gateway_server['url']}/rpc",
            data=pickle.dumps(_payload("SELECT sum(i*i) FROM range(600000000) t(i)")),
            headers={"X-Chan-Lan-Token": gateway_server["token"]},
            timeout=120,
        )
        result["ok"] = pickle.loads(resp.content).get("ok")
        result["secs"] = time.monotonic() - started

    thread = threading.Thread(target=slow, daemon=True)
    thread.start()
    time.sleep(0.5)

    t0 = time.monotonic()
    resp = requests.get(f"{gateway_server['url']}/health", timeout=5)
    elapsed = time.monotonic() - t0

    assert resp.status_code == 200
    assert elapsed < 2.5, f"/health 被长 RPC 阻塞了 {elapsed:.2f}s"
    assert thread.is_alive(), "长 RPC 已提前结束，测不出并发；请加大 range()"
    thread.join(timeout=180)
    assert result.get("ok") is True
