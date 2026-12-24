"""LAN 客户端工具（WebAPI/lan_client.py）单元测试。"""

from __future__ import annotations

import json
import socket
import threading

import pytest
from psycopg2.extensions import parse_dsn

from WebAPI.lan_client import build_remote_pg_dsn, discover_hosts, probe_duckdb


def test_build_remote_pg_dsn_replaces_host_keyword_and_uri():
    base = "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres"
    out = build_remote_pg_dsn(base, "192.168.1.5")
    assert parse_dsn(out) == {
        "host": "192.168.1.5",
        "port": "5432",
        "dbname": "chan",
        "user": "postgres",
        "password": "postgres",
    }
    uri = "postgresql://u:p@127.0.0.1:5432/chan"
    out2 = build_remote_pg_dsn(uri, "192.168.1.5")
    parts = parse_dsn(out2)
    assert parts["host"] == "192.168.1.5"
    assert parts["dbname"] == "chan"
    assert parts["user"] == "u"
    assert parts["password"] == "p"


def test_discover_hosts_reads_gateway_udp_response():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(0.2)
    port = sock.getsockname()[1]
    stop = threading.Event()

    def responder():
        while not stop.is_set():
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.strip() == b"CHAN_LAN_DISCOVER":
                body = {
                    "service": "chan-lan",
                    "version": 1,
                    "duckdb_port": 18012,
                    "pg_port": 5432,
                }
                sock.sendto(json.dumps(body).encode("utf-8"), addr)

    thread = threading.Thread(target=responder, daemon=True)
    thread.start()
    try:
        hosts = discover_hosts(port, timeout=0.8, targets=("127.0.0.1",))
    finally:
        stop.set()
        sock.close()
        thread.join(timeout=2)

    assert len(hosts) == 1
    assert hosts[0]["host"] == "127.0.0.1"
    assert hosts[0]["duckdb_port"] == 18012
    assert hosts[0]["pg_port"] == 5432


def test_directed_broadcast_targets_are_valid_ipv4():
    """默认发现除受限广播外还发各网卡的子网定向广播（绕开 Windows 丢弃 255.255.255.255）。"""
    import socket

    from WebAPI.lan_client import _directed_broadcast_targets

    targets = _directed_broadcast_targets()
    assert isinstance(targets, list)
    for t in targets:
        # 必须是合法 IPv4 且不是单播/环回地址
        socket.inet_aton(t)
        assert not t.startswith("127.")
        assert not t.startswith("0.")


def test_probe_duckdb_raises_on_unreachable_gateway():
    with pytest.raises(RuntimeError):
        probe_duckdb("http://127.0.0.1:1", token="x", timeout=0.5)


def test_verify_token_fingerprint_blocks_rogue_gateway():
    """发现应答可伪造：指纹不符时必须拒绝把 token 发出去。"""
    import hashlib

    from WebAPI.lan_client import verify_token_fingerprint

    token = "good-token"
    fp = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]

    # 指纹匹配 → 放行
    verify_token_fingerprint({"token_required": True, "token_fingerprint": fp}, token)
    # 指纹不符（冒充者）→ 拒绝
    with pytest.raises(RuntimeError):
        verify_token_fingerprint(
            {"token_required": True, "token_fingerprint": "deadbeef1234"}, token
        )
    # 冒充者声称「无需 token」以绕过校验 → 带 token 时必须拒绝发送
    with pytest.raises(RuntimeError):
        verify_token_fingerprint({"token_required": False, "token_fingerprint": fp}, token)
    # 冒充者省略指纹字段 → 不能当作旧网关放行
    with pytest.raises(RuntimeError):
        verify_token_fingerprint({"token_required": True}, token)
    # 未提供 token 时无需校验（是否接受该 host 由调用方决定）
    verify_token_fingerprint({"token_required": False, "token_fingerprint": fp}, "")
