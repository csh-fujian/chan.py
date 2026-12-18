"""tests/DataAPI 共享夹具。

数据层测试一律只写 ``tmp_path`` 下的临时库文件：不触网、不连 PG、
不碰默认库 ``Data/kl_store.duckdb``。
"""

from __future__ import annotations

import pytest


@pytest.fixture
def tmp_db_path(tmp_path) -> str:
    """临时 DuckDB 单文件路径。"""
    return str(tmp_path / "t.duckdb")


@pytest.fixture
def gateway_server(tmp_db_path, monkeypatch):
    """在临时端口启动 LAN DuckDB 网关线程，yield ``{url, token, db_path}``。"""
    import socket
    import threading
    import time

    import requests
    import uvicorn

    from WebAPI import lan_gateway

    token = "test-lan-token-secret"
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    monkeypatch.setenv("DUCKDB_PATH", tmp_db_path)
    monkeypatch.setenv("CHAN_LAN_TOKEN", token)
    monkeypatch.setenv("CHAN_LAN_DISCOVERY", "0")

    config = uvicorn.Config(
        lan_gateway.app, host="127.0.0.1", port=port, log_level="warning"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10
    last_err = None
    while time.time() < deadline:
        try:
            resp = requests.get(url + "/health", timeout=1)
            if resp.status_code == 200:
                break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.05)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        pytest.fail(f"gateway did not start: {last_err}")

    try:
        yield {"url": url, "token": token, "db_path": tmp_db_path}
    finally:
        server.should_exit = True
        thread.join(timeout=5)

