"""编码工具的路径 jail、敏感文件、检查命令与脱敏。"""

from __future__ import annotations

from pathlib import Path

from WebAPI.dev_agent import coding_tools


def _tools(tmp_path: Path, **kwargs) -> coding_tools.CodingTools:
    return coding_tools.CodingTools(tmp_path, python_exe="python", **kwargs)


def test_list_read_search_and_skip_sensitive(tmp_path):
    (tmp_path / "WebAPI").mkdir()
    (tmp_path / "WebAPI" / "a.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    (tmp_path / "Script").mkdir()
    (tmp_path / "Script" / "env.local.sh").write_text("export SECRET=abc\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=xyz\n", encoding="utf-8")
    (tmp_path / "Log").mkdir()
    (tmp_path / "Log" / "x.log").write_text("log\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")

    tools = _tools(tmp_path)
    listed = tools.list_files("**/*.py")
    assert "WebAPI/a.py" in listed
    assert "Script/env.local.sh" not in listed
    assert ".env" not in listed

    assert "def hello" in tools.read_file("WebAPI/a.py")
    found = tools.search_code("hello", "WebAPI")
    assert "WebAPI/a.py:1" in found

    for path in ("Script/env.local.sh", ".env", "Log/x.log", ".git/config"):
        result = tools.read_file(path)
        assert "拒绝" in result or "不存在" in result
        assert "SECRET" not in result and "TOKEN" not in result


def test_path_jail_rejects_outside_and_traversal(tmp_path):
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("top secret", encoding="utf-8")
    tools = _tools(tmp_path)
    for path in ("../outside-secret.txt", str(outside)):
        result = tools.read_file(path)
        assert "工作树之外" in result
        assert "top secret" not in result
    write = tools.write_file("../evil.py", "x")
    assert "工作树之外" in write


def test_write_replace_and_size_limits(tmp_path):
    tools = _tools(tmp_path)
    assert "已写入" in tools.write_file("WebAPI/new.py", "value = 1\n")
    assert "已更新" in tools.replace_text("WebAPI/new.py", "value = 1", "value = 2")
    assert (tmp_path / "WebAPI" / "new.py").read_text(encoding="utf-8") == "value = 2\n"
    tools.write_file("WebAPI/dup.py", "x = 1\nx = 2\n")
    too_many = tools.replace_text("WebAPI/dup.py", "x", "y")
    assert "出现 2 次" in too_many
    assert "过长" in tools.write_file("WebAPI/big.py", "x" * 200_001)


def test_secret_values_redacted_from_outputs(tmp_path):
    tools = _tools(tmp_path, secret_values=["supersecret123"])
    tools.write_file("a.txt", "key=supersecret123\n")
    assert "supersecret123" not in tools.read_file("a.txt")
    assert "***" in tools.read_file("a.txt")
    assert "supersecret123" not in tools.search_code("key", ".")


def test_run_checks_only_allows_fixed_commands(tmp_path, monkeypatch):
    (tmp_path / "tests").mkdir()
    tools = _tools(tmp_path)
    assert "只能是" in tools.run_checks("rm -rf /")
    calls: list = []

    class _Result:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return _Result()

    monkeypatch.setattr(coding_tools.subprocess, "run", fake_run)

    out = tools.run_checks("pytest", ["tests"])
    assert "exit=0" in out
    assert calls[0][0][0] == "python"
    assert calls[0][0][1:3] == ["-m", "pytest"]
    ci = tools.run_checks("ci")
    assert calls[1][0] == ["bash", "Script/ci_gate.sh"]
    assert "exit=0" in ci


def test_finish_sets_summary(tmp_path):
    tools = _tools(tmp_path)
    assert tools.finish("done") 
    assert tools.finished is True
    assert tools.finish_summary == "done"
