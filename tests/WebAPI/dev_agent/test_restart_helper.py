"""自重启 helper：PID 查找、多进程拒绝、停止/启动/健康检查。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from WebAPI.dev_agent import restart_helper


class _Proc:
    pid = 456


def test_restart_success(monkeypatch):
    calls: list = []
    monkeypatch.setattr(restart_helper, "find_listener_pids", lambda port: [123])
    monkeypatch.setattr(
        restart_helper,
        "stop_pid",
        lambda pid, timeout=30: calls.append(("stop", pid)) or True,
    )
    monkeypatch.setattr(restart_helper, "wait_port_free", lambda port, timeout=30: True)
    monkeypatch.setattr(
        restart_helper,
        "start_backend",
        lambda root, port: calls.append(("start", port)) or _Proc(),
    )
    monkeypatch.setattr(restart_helper, "wait_health", lambda port, timeout: True)

    result = restart_helper.restart_backend(port=8123, root=Path("."))

    assert result["ok"] is True
    assert result["new_pid"] == 456
    assert calls == [("stop", 123), ("start", 8123)]


def test_multiple_listeners_refuse_to_kill(monkeypatch):
    monkeypatch.setattr(restart_helper, "find_listener_pids", lambda port: [1, 2])
    monkeypatch.setattr(
        restart_helper,
        "stop_pid",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应强杀")),
    )

    result = restart_helper.restart_backend(port=8001, root=Path("."))

    assert result["ok"] is False
    assert "多个监听进程" in result["error"]


def test_health_timeout_reports_failure(monkeypatch):
    monkeypatch.delenv("CHAN_BACKEND_PID", raising=False)
    monkeypatch.setattr(restart_helper, "find_listener_pids", lambda port: [])
    monkeypatch.setattr(
        restart_helper,
        "stop_pid",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("无监听进程时不应强杀")),
    )
    monkeypatch.setattr(restart_helper, "wait_port_free", lambda port, timeout=30: True)
    monkeypatch.setattr(restart_helper, "start_backend", lambda root, port: _Proc())
    monkeypatch.setattr(restart_helper, "wait_health", lambda port, timeout: False)

    result = restart_helper.restart_backend(port=8001, root=Path("."), timeout=1)

    assert result["ok"] is False
    assert "健康检查" in result["error"]


def test_stop_failure_reports(monkeypatch):
    monkeypatch.setattr(restart_helper, "find_listener_pids", lambda port: [123])
    monkeypatch.setattr(restart_helper, "stop_pid", lambda pid, timeout=30: False)

    result = restart_helper.restart_backend(port=8001, root=Path("."))

    assert result["ok"] is False
    assert "未能退出" in result["error"]


def test_fallback_to_backend_pid_env(monkeypatch):
    monkeypatch.setattr(restart_helper, "find_listener_pids", lambda port: [])
    monkeypatch.setenv("CHAN_BACKEND_PID", "123")
    stopped: list = []
    monkeypatch.setattr(
        restart_helper,
        "stop_pid",
        lambda pid, timeout=30: stopped.append(pid) or True,
    )
    monkeypatch.setattr(restart_helper, "wait_port_free", lambda port, timeout=30: True)
    monkeypatch.setattr(restart_helper, "start_backend", lambda root, port: _Proc())
    monkeypatch.setattr(restart_helper, "wait_health", lambda port, timeout: True)

    result = restart_helper.restart_backend(port=8001, root=Path("."))

    assert result["ok"] is True
    assert stopped == [123]


def test_find_listener_pids_parses_lsof(monkeypatch):
    captured = {}

    def fake_run(cmd, *a, **k):
        captured["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout="12\n34\n12\n")

    monkeypatch.setattr(restart_helper.subprocess, "run", fake_run)
    assert restart_helper.find_listener_pids(8001) == [12, 34]
    assert "-sTCP:LISTEN" in captured["cmd"]


def test_wait_health_uses_health_endpoint(monkeypatch):
    called: list = []

    class _Resp:
        status_code = 200

        def json(self):
            return {"status": "ok"}

    def fake_get(url, timeout=2):
        called.append(url)
        return _Resp()

    monkeypatch.setattr(restart_helper.requests, "get", fake_get)
    assert restart_helper.wait_health(8123, timeout=1) is True
    assert called == ["http://127.0.0.1:8123/api/health"]


def test_start_backend_uses_env_port_and_script(tmp_path, monkeypatch):
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(restart_helper.subprocess, "Popen", fake_popen)

    restart_helper.start_backend(tmp_path, 8123)

    assert captured["cmd"] == ["bash", "Script/start_backend.sh"]
    assert captured["cwd"] == str(tmp_path)
    assert captured["env"]["PORT"] == "8123"
    assert captured["stdin"] is restart_helper.subprocess.DEVNULL
    assert captured["start_new_session"] is True
    assert (tmp_path / "Log").exists()
