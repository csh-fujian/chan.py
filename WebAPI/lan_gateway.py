# -*- coding: utf-8 -*-
"""LAN DuckDB 数据网关（运行在 Mac 端，供同局域网的 Windows 透明远程访问）。

接口：
- ``GET /health``：返回服务标识与是否需要 token（不含 token 本身）。
- ``POST /rpc``：请求体为 pickle 封包
  ``{"sql", "params", "read_only", "registers"}``；
  ``registers`` 的 DataFrame 先 ``conn.register`` 再执行 SQL。
  成功返回 ``{"ok": True, "columns": [...], "rows": [...]}``；
  SQL 异常返回 ``{"ok": False, "error_type", "error"}``（HTTP 200）。

连接语义与本地 ``KLineStore`` 一致：按操作短连接、锁冲突自旋；
``read_only=False`` 的请求在进程内全局写锁内串行执行。本模块不出现裸
``duckdb.connect``（由 ``KLineStore`` 统一连接入口约束）。

安全约定：``/rpc`` 反序列化 pickle（等同远程代码执行），因此**必须**配置
``CHAN_LAN_TOKEN``；未配置时 ``/rpc`` 一律 403，只有显式
``CHAN_LAN_ALLOW_NO_TOKEN=1``（本机冒烟）才放行。``/health`` 只暴露 token
的单向指纹（sha256 前 12 位），不暴露 token 本身，供客户端在发出 token 前
校验网关身份。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import pickle
import socket
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

log = logging.getLogger("WebAPI.lan_gateway")

SERVICE_NAME = "chan-lan-duckdb"
PROTOCOL_VERSION = 1
DISCOVERY_PAYLOAD = b"CHAN_LAN_DISCOVER"

_WRITE_LOCK = threading.Lock()


def _db_path() -> str:
    raw = os.environ.get("DUCKDB_PATH", "").strip()
    if raw:
        return raw
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "Data", "kl_store.duckdb")


def _token() -> str:
    return os.environ.get("CHAN_LAN_TOKEN", "")


def _token_fingerprint(token: str) -> str | None:
    """token 的单向指纹（sha256 前 12 位十六进制）。

    用于客户端在**发出 token 之前**确认对方确实是持有该 token 的网关：
    指纹不可逆，泄露它不等于泄露 token（token 为 128 位随机）。
    """
    if not token:
        return None
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def _allow_no_token() -> bool:
    """显式放行无鉴权模式（仅供本机冒烟；默认关闭）。

    ``/rpc`` 反序列化 pickle，等价于远程代码执行，因此默认必须配置 token。
    """
    return os.environ.get("CHAN_LAN_ALLOW_NO_TOKEN", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _rpc_enabled() -> bool:
    return bool(_token()) or _allow_no_token()


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value


def _discovery_port() -> int:
    if os.environ.get("CHAN_LAN_DISCOVERY", "1").strip().lower() in (
        "0",
        "false",
        "off",
        "no",
    ):
        return 0
    port = _env_int("CHAN_LAN_DISCOVERY_PORT", 8013)
    return port if port > 0 else 0


def _discovery_response() -> bytes:
    return json.dumps(
        {
            "service": "chan-lan",
            "version": PROTOCOL_VERSION,
            "duckdb_port": _env_int("CHAN_LAN_DUCKDB_PORT", 8012),
            "pg_port": _env_int("CHAN_LAN_PG_PORT", 5432),
        }
    ).encode("utf-8")


def _discovery_loop(port: int, stop: threading.Event) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
        sock.settimeout(0.5)
    except OSError as exc:
        log.warning("LAN 发现端口 %s 绑定失败（不影响 /rpc）：%s", port, exc)
        sock.close()
        return

    try:
        while not stop.is_set():
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.strip() == DISCOVERY_PAYLOAD:
                try:
                    sock.sendto(_discovery_response(), addr)
                except OSError:
                    pass
    finally:
        sock.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not _rpc_enabled():
        log.warning(
            "CHAN_LAN_TOKEN 未配置且未设置 CHAN_LAN_ALLOW_NO_TOKEN=1："
            "/rpc 已拒绝所有请求（pickle 反序列化等同远程代码执行）"
        )
    stop_event = threading.Event()
    thread = None
    port = _discovery_port()
    if port > 0:
        thread = threading.Thread(
            target=_discovery_loop,
            args=(port, stop_event),
            daemon=True,
            name="lan-discovery",
        )
        thread.start()
    try:
        yield
    finally:
        stop_event.set()
        if thread is not None:
            thread.join(timeout=2)


app = FastAPI(title="chan LAN DuckDB gateway", lifespan=lifespan)


@app.get("/health")
def health():
    token = _token()
    return {
        "ok": True,
        "service": SERVICE_NAME,
        "version": PROTOCOL_VERSION,
        "token_required": bool(token),
        "token_fingerprint": _token_fingerprint(token),
        "rpc_enabled": _rpc_enabled(),
        "pid": os.getpid(),
    }


def _execute_rpc(db_path: str, payload: dict) -> dict:
    from ChanAnalyse.DataAPI.KLineStore import KLineStore

    sql = payload.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        return {"ok": False, "error_type": "ValueError", "error": "sql 不能为空"}
    params = payload.get("params") or []
    read_only = bool(payload.get("read_only", False))
    registers = payload.get("registers") or {}
    if not isinstance(registers, dict):
        return {
            "ok": False,
            "error_type": "ValueError",
            "error": "registers 必须是 dict[name, DataFrame]",
        }

    def _run() -> dict:
        conn = KLineStore._connect_local(db_path, read_only=read_only)
        try:
            for name, df in registers.items():
                conn.register(name, df)
            result = conn.execute(sql, params)
            columns = []
            rows = []
            desc = getattr(result, "description", None)
            if desc:
                columns = [col[0] for col in desc]
                rows = result.fetchall()
            return {"ok": True, "columns": columns, "rows": rows}
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    try:
        if read_only:
            return _run()
        with _WRITE_LOCK:
            return _run()
    except Exception as exc:  # noqa: BLE001
        log.warning("RPC 执行失败（read_only=%s）：%s", read_only, exc)
        return {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}


@app.post("/rpc")
async def rpc(request: Request):
    expected = _token()
    if not expected:
        # /rpc 反序列化 pickle，等价于远程代码执行：无 token 时默认拒绝，
        # 只有显式 CHAN_LAN_ALLOW_NO_TOKEN=1（本机冒烟）才放行。
        if not _allow_no_token():
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "gateway has no CHAN_LAN_TOKEN; /rpc refused "
                    "(set CHAN_LAN_TOKEN, or CHAN_LAN_ALLOW_NO_TOKEN=1 for local smoke)"
                },
            )
    else:
        provided = request.headers.get("X-Chan-Lan-Token", "")
        # 按 bytes 比较：str 比较在任一方含非 ASCII 字符时抛 TypeError，
        # 会让未授权请求变成 500 而不是 401。
        if not hmac.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        ):
            return JSONResponse(status_code=401, content={"detail": "invalid token"})

    body = await request.body()
    try:
        payload = pickle.loads(body)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=400, content={"detail": f"invalid pickle payload: {exc}"}
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400, content={"detail": "payload must be a dict"}
        )

    # DuckDB 执行是阻塞调用：必须放线程池，否则会独占 uvicorn 事件循环，
    # 让 /health 与并发读请求在整段 RPC 期间全部挂起。
    outcome = await run_in_threadpool(_execute_rpc, _db_path(), payload)
    return Response(
        content=pickle.dumps(outcome, protocol=4),
        media_type="application/octet-stream",
    )
