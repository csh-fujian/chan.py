# -*- coding: utf-8 -*-
"""LAN 局域网接入客户端工具（Windows 侧发现 Mac、探测网关/PG、构造 DSN）。

也可作为 CLI 使用（由 ``Script/lan_win.sh`` 调用）：
- ``python -m WebAPI.lan_client discover [--port N] [--first]``
- ``python -m WebAPI.lan_client probe-gateway --url URL [--token T]``
- ``python -m WebAPI.lan_client probe-pg --dsn DSN``
- ``python -m WebAPI.lan_client build-pg-dsn --base-dsn DSN --host IP``
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import sys
import time

import requests

DISCOVERY_PORT_DEFAULT = 8013
DISCOVERY_PAYLOAD = b"CHAN_LAN_DISCOVER"


def _directed_broadcast_targets() -> list[str]:
    """本机各 IPv4 网卡的子网定向广播地址（如 192.168.10.255）。

    Windows 上发往 255.255.255.255 的受限广播常被系统路由/防火墙丢掉
    （同一 Wi-Fi 下也收不到 Mac 的应答），而发往本网段的定向广播能到达。
    优先用 psutil 取精确掩码；不可用时退回「按本机出口 IP 假设 /24」。
    """
    pairs: list[tuple[str, str]] = []
    try:
        import psutil

        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if getattr(a, "family", None) == socket.AF_INET and a.address and a.netmask:
                    pairs.append((a.address, a.netmask))
    except Exception:  # noqa: BLE001 - 仅做尽力而为的发现，失败退回 /24
        pairs = []

    if not pairs:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.connect(("8.8.8.8", 80))
                local_ip = probe.getsockname()[0]
            finally:
                probe.close()
            pairs = [(local_ip, "255.255.255.0")]
        except OSError:
            pairs = []

    targets: list[str] = []
    for ip, netmask in pairs:
        try:
            ip_int = int.from_bytes(socket.inet_aton(ip), "big")
            mask_int = int.from_bytes(socket.inet_aton(netmask), "big")
        except OSError:
            continue
        if ip.startswith("127.") or ip.startswith("169.254."):
            continue
        broadcast = (ip_int & mask_int) | (~mask_int & 0xFFFFFFFF)
        bcast = socket.inet_ntoa(broadcast.to_bytes(4, "big"))
        if bcast not in targets:
            targets.append(bcast)
    return targets


def discover_hosts(
    port: int = DISCOVERY_PORT_DEFAULT,
    timeout: float = 2.0,
    targets: tuple[str, ...] = ("255.255.255.255",),
) -> list[dict]:
    """UDP 广播发现局域网内运行中的 Mac DuckDB 网关。

    默认除受限广播 255.255.255.255 外，还向各网卡的子网定向广播地址各发一份，
    以绕开 Windows 丢弃受限广播的问题。
    """
    send_targets = list(targets)
    if "255.255.255.255" in send_targets:
        for extra in _directed_broadcast_targets():
            if extra not in send_targets:
                send_targets.append(extra)

    found: list[dict] = []
    seen: set[tuple] = set()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.2)
        for target in send_targets:
            try:
                sock.sendto(DISCOVERY_PAYLOAD, (target, int(port)))
            except OSError:
                continue
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                info = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(info, dict) or info.get("service") != "chan-lan":
                continue
            key = (addr[0], info.get("duckdb_port"))
            if key in seen:
                continue
            seen.add(key)
            entry = dict(info)
            entry["host"] = addr[0]
            found.append(entry)
    finally:
        sock.close()
    return found


def gateway_health(base_url: str, timeout: float = 3.0) -> dict:
    """GET /health；不可达或响应异常抛 RuntimeError。"""
    url = base_url.rstrip("/") + "/health"
    try:
        resp = requests.get(url, timeout=timeout)
    except requests.RequestException as exc:
        raise RuntimeError(f"无法连接 DuckDB 网关 {base_url}：{exc}") from exc
    if resp.status_code != 200:
        raise RuntimeError(f"DuckDB 网关 /health 返回 HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError("DuckDB 网关 /health 响应不是 JSON") from exc
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError("DuckDB 网关 /health 返回 ok=false")
    return data


def verify_token_fingerprint(health: dict, token: str) -> None:
    """在把 token 发出去之前，确认对方确实是持有该 token 的网关。

    UDP 发现无鉴权，任何局域网设备都能伪造 ``service=chan-lan`` 应答；先比对
    ``/health`` 里的 token 指纹（sha256 前 12 位），指纹不符就拒绝发送 token 与
    PG_DSN，避免把凭据交给冒充者。冒充者声称「无需 token」或省略指纹字段都拒绝。
    """
    if not token:
        return
    if not health.get("token_required"):
        raise RuntimeError(
            "网关声称无需 token，拒绝向其发送 token（可能是伪造的发现应答；"
            "请用 --host 明确指定 Mac 的地址）"
        )
    expected = health.get("token_fingerprint")
    if not expected:
        raise RuntimeError(
            "网关 /health 缺少 token 指纹，无法验证其身份（请确认 Mac 端已运行最新网关）"
        )
    actual = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
    if actual != expected:
        raise RuntimeError(
            "网关 token 指纹不匹配（可能是伪造的发现应答）：已拒绝发送 token"
        )


def probe_duckdb(base_url: str, token: str = "", timeout: float = 5.0) -> None:
    """通过 /rpc 执行 SELECT 1 校验网关与 token；失败抛 RuntimeError。"""
    from ChanAnalyse.DataAPI.RemoteDuckDB import RemoteDuckDBConnection

    try:
        health = gateway_health(base_url, timeout=min(float(timeout), 3.0))
        verify_token_fingerprint(health, token)
        if health.get("rpc_enabled") is False:
            raise RuntimeError(
                "网关未配置 CHAN_LAN_TOKEN，/rpc 已拒绝所有请求（Mac 端请重跑 Script/lan_mac.sh）"
            )
        try:
            with RemoteDuckDBConnection(
                base_url, read_only=True, token=token, timeout=timeout
            ) as conn:
                row = conn.execute("SELECT 1").fetchone()
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).lower()
            if "does not exist" not in msg or "read-only" not in msg:
                raise
            # Mac 还没灌过数时 DuckDB 文件尚不存在：只读探测会被网关拒绝。
            # 用写连接重试（与本地一致：读写操作自动建库），同时也验证了可写。
            with RemoteDuckDBConnection(
                base_url, read_only=False, token=token, timeout=timeout
            ) as conn:
                row = conn.execute("SELECT 1").fetchone()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"DuckDB 网关探测失败（{base_url}）：{exc}") from exc
    if not row or row[0] != 1:
        raise RuntimeError(f"DuckDB 网关探测返回异常（{base_url}）")


def check_pg(dsn: str, timeout: int = 3) -> None:
    """连接 Mac PostgreSQL 并执行 SELECT 1；失败抛 RuntimeError。"""
    import psycopg2

    try:
        conn = psycopg2.connect(dsn, connect_timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"连接 PostgreSQL 失败：{exc}") from exc
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            row = cur.fetchone()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"PostgreSQL 查询失败：{exc}") from exc
    finally:
        conn.close()
    if not row or row[0] != 1:
        raise RuntimeError("PostgreSQL 探测返回异常")


def build_remote_pg_dsn(base_dsn: str, host: str) -> str:
    """保留 base_dsn 其余字段，仅把 host 替换为 Mac 的局域网 IP。"""
    from psycopg2.extensions import make_dsn, parse_dsn

    parts = parse_dsn(base_dsn or "")
    parts["host"] = host
    return make_dsn(**parts)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m WebAPI.lan_client")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_discover = sub.add_parser("discover", help="UDP 发现局域网 Mac 网关")
    p_discover.add_argument("--port", type=int, default=DISCOVERY_PORT_DEFAULT)
    p_discover.add_argument("--timeout", type=float, default=2.0)
    p_discover.add_argument("--targets", default="255.255.255.255")
    p_discover.add_argument(
        "--first", action="store_true", help="只输出第一条 host 与 duckdb_port"
    )

    p_gw = sub.add_parser("probe-gateway", help="探测 DuckDB 网关 /rpc")
    p_gw.add_argument("--url", required=True)
    p_gw.add_argument("--token", default="")
    p_gw.add_argument("--timeout", type=float, default=5.0)

    p_pg = sub.add_parser("probe-pg", help="探测 PostgreSQL 连通性")
    p_pg.add_argument("--dsn", default="")
    p_pg.add_argument(
        "--dsn-env",
        default="",
        help="从该环境变量读取 DSN（避免口令出现在进程命令行）",
    )

    p_dsn = sub.add_parser("build-pg-dsn", help="生成指向 Mac 的 PG_DSN")
    p_dsn.add_argument("--base-dsn", required=True)
    p_dsn.add_argument("--host", required=True)

    p_health = sub.add_parser("health", help="读取网关 /health")
    p_health.add_argument("--url", required=True)
    return parser


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.cmd == "discover":
            targets = tuple(t for t in args.targets.split(",") if t)
            hosts = discover_hosts(args.port, timeout=args.timeout, targets=targets)
            if not hosts:
                print(
                    "未发现局域网内的 Mac 网关：请确认两台机器在同一局域网、"
                    f"Mac 已运行 Script/lan_mac.sh，且 Mac 防火墙放行 UDP {args.port}",
                    file=sys.stderr,
                )
                return 1
            if args.first:
                first = hosts[0]
                print(f"{first['host']} {first.get('duckdb_port', 8012)}")
            else:
                print(json.dumps(hosts, ensure_ascii=False))
            return 0
        if args.cmd == "probe-gateway":
            probe_duckdb(args.url, args.token, timeout=args.timeout)
            print(f"✓ DuckDB 网关可用：{args.url}")
            return 0
        if args.cmd == "probe-pg":
            dsn = args.dsn
            if not dsn and args.dsn_env:
                dsn = os.environ.get(args.dsn_env, "")
            if not dsn:
                print("✗ 需要 --dsn 或 --dsn-env 指向含连接串的环境变量", file=sys.stderr)
                return 1
            check_pg(dsn)
            print("✓ PostgreSQL 可用")
            return 0
        if args.cmd == "build-pg-dsn":
            print(build_remote_pg_dsn(args.base_dsn, args.host))
            return 0
        if args.cmd == "health":
            print(json.dumps(gateway_health(args.url), ensure_ascii=False))
            return 0
    except RuntimeError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
