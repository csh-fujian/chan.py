# -*- coding: utf-8 -*-
"""后端自重启助手（由代码任务 worker 在合并成功后调用）。

步骤：按端口找当前监听进程（macOS lsof，回退 CHAN_BACKEND_PID）→ TERM 等待退出 →
等端口释放 → 以同一环境执行 ``Script/start_backend.sh`` → 轮询 ``/api/health``。
检测到多个监听进程（可能 --reload）时拒绝强杀，避免误杀。
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

log = logging.getLogger("dev_agent.restart")

_MODULE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PORT = 8001
HEALTH_TIMEOUT_SECONDS = 60
STOP_TIMEOUT_SECONDS = 30
PORT_FREE_TIMEOUT_SECONDS = 30


def _port() -> int:
    try:
        return int(os.environ.get("PORT", str(DEFAULT_PORT)))
    except (TypeError, ValueError):
        return DEFAULT_PORT


def find_listener_pids(port: int) -> list[int]:
    """按端口查监听 PID；lsof 不可用或没有结果时返回空列表。"""
    try:
        result = subprocess.run(
            ["lsof", "-nP", "-ti", f"tcp:{int(port)}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    pids: list[int] = []
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line.isdigit():
            pid = int(line)
            if pid not in pids:
                pids.append(pid)
    return pids


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop_pid(pid: int, timeout: float = STOP_TIMEOUT_SECONDS) -> bool:
    """SIGTERM → 等待退出 → 超时 SIGKILL；返回是否已退出。"""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError as e:
        log.warning("向进程 %s 发送 SIGTERM 失败: %s", pid, e)
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.2)
    return not _pid_alive(pid)


def port_in_use(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        return sock.connect_ex(("127.0.0.1", int(port))) == 0
    except OSError:
        return False
    finally:
        sock.close()


def wait_port_free(port: int, timeout: float = PORT_FREE_TIMEOUT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not port_in_use(port):
            return True
        time.sleep(0.5)
    return not port_in_use(port)


def wait_health(port: int, timeout: float = HEALTH_TIMEOUT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{int(port)}/api/health"
    while time.monotonic() < deadline:
        try:
            resp = requests.get(url, timeout=2)
            if resp.status_code == 200:
                try:
                    if (resp.json() or {}).get("status") == "ok":
                        return True
                except ValueError:
                    return True
        except requests.RequestException:
            pass
        time.sleep(1)
    return False


def start_backend(root: Path, port: int) -> subprocess.Popen:
    """以同一环境执行既有启动脚本（继承环境；不打印密钥）。"""
    log_dir = Path(root) / "Log"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"backend_{datetime.now():%Y%m%d_%H%M%S}.log"
    env = dict(os.environ)
    env["PORT"] = str(int(port))
    log_file = open(log_path, "a", encoding="utf-8")  # noqa: SIM115
    try:
        proc = subprocess.Popen(
            ["bash", "Script/start_backend.sh"],
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        log_file.close()
    log.info("已启动后端进程 pid=%s port=%s log=%s", proc.pid, port, log_path)
    return proc


def restart_backend(
    *,
    port: int | None = None,
    timeout: float | None = None,
    root: Path | None = None,
    lsof_pids: list[int] | None = None,
) -> dict:
    """停止旧服务并启动新服务；返回 ``{ok, port, pids, error?}``。"""
    port = int(port or _port())
    timeout = float(
        timeout
        if timeout is not None
        else os.environ.get("DEV_RESTART_HEALTH_TIMEOUT_SECONDS", str(HEALTH_TIMEOUT_SECONDS))
    )
    root = Path(root) if root is not None else _MODULE_ROOT
    pids = list(lsof_pids) if lsof_pids is not None else find_listener_pids(port)
    if not pids:
        fallback = os.environ.get("CHAN_BACKEND_PID", "").strip()
        if fallback.isdigit():
            pids = [int(fallback)]
    if len(pids) > 1:
        return {
            "ok": False,
            "port": port,
            "pids": pids,
            "error": "检测到多个监听进程（可能使用了 --reload），拒绝强杀；请人工重启",
        }
    for pid in pids:
        if not stop_pid(pid):
            return {
                "ok": False,
                "port": port,
                "pids": pids,
                "error": f"旧进程 {pid} 未能退出",
            }
    if not wait_port_free(port):
        return {
            "ok": False,
            "port": port,
            "pids": pids,
            "error": f"端口 {port} 未释放",
        }
    try:
        proc = start_backend(root, port)
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "port": port,
            "pids": pids,
            "error": f"启动脚本失败：{type(e).__name__}: {e}",
        }
    if not wait_health(port, timeout):
        return {
            "ok": False,
            "port": port,
            "pids": pids,
            "new_pid": proc.pid,
            "error": f"新服务在 {int(timeout)} 秒内未通过健康检查",
        }
    return {"ok": True, "port": port, "pids": pids, "new_pid": proc.pid}


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    result = restart_backend()
    log.info("restart result: %s", {k: v for k, v in result.items() if k != "error"} if result.get("ok") else result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
