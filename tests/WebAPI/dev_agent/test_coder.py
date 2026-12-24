"""编码 agent 循环：工具调用、finish、步数/异常收尾。"""

from __future__ import annotations

import json

from WebAPI import llm_client
from WebAPI.dev_agent import coder, coding_tools


def _job():
    return {
        "id": 1,
        "title": "加功能",
        "request_text": "给系统加个功能",
        "plan": "改 WebAPI",
        "validation": "跑测试",
    }


def _stream(*events):
    def _fake(messages, tools=None, **kwargs):
        yield from events

    return _fake


def _done(tool_calls):
    return {
        "type": "done",
        "tool_calls": tool_calls,
        "usage": {},
        "finish_reason": "tool_calls",
    }


def test_finish_returns_summary_and_runs_prior_tools(tmp_path, monkeypatch):
    tools = coding_tools.CodingTools(tmp_path, python_exe="python", secret_values=[])
    calls: list = []

    def fake(messages, tools=None, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            yield {
                "type": "done",
                "tool_calls": [
                    {
                        "id": "1",
                        "name": "write_file",
                        "arguments": json.dumps(
                            {"path": "a.py", "content": "x = 1\n"}
                        ),
                    }
                ],
                "usage": {},
            }
        else:
            yield _done(
                [
                    {
                        "id": "2",
                        "name": "finish",
                        "arguments": json.dumps({"summary": "已新增 a.py"}),
                    }
                ]
            )

    monkeypatch.setattr(llm_client, "chat_stream", fake)

    result = coder.run_coding_agent(_job(), tmp_path, tools, max_steps=5, timeout=30)

    assert result["ok"] is True
    assert result["summary"] == "已新增 a.py"
    assert tools.finished is True
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    assert len(calls) == 2
    assert any(msg.get("role") == "tool" for msg in calls[1])


def test_no_tool_calls_returns_text_summary(tmp_path, monkeypatch):
    tools = coding_tools.CodingTools(tmp_path, python_exe="python", secret_values=[])
    monkeypatch.setattr(
        llm_client,
        "chat_stream",
        _stream({"type": "text", "text": "改好了"}, _done([])),
    )

    result = coder.run_coding_agent(_job(), tmp_path, tools, max_steps=2, timeout=30)

    assert result["ok"] is True
    assert result["summary"] == "改好了"


def test_step_limit_fails_without_merge_signal(tmp_path, monkeypatch):
    tools = coding_tools.CodingTools(tmp_path, python_exe="python", secret_values=[])
    call = {
        "id": "1",
        "name": "list_files",
        "arguments": json.dumps({"pattern": "**/*"}),
    }
    monkeypatch.setattr(
        llm_client,
        "chat_stream",
        _stream(_done([call]), _done([call]), _done([call])),
    )

    result = coder.run_coding_agent(_job(), tmp_path, tools, max_steps=2, timeout=30)

    assert result["ok"] is False
    assert "最大步数" in result["error"]


def test_llm_exception_is_reported(tmp_path, monkeypatch):
    tools = coding_tools.CodingTools(tmp_path, python_exe="python", secret_values=[])

    def fake(messages, tools=None, **kwargs):
        raise llm_client.LLMError("上游不可用")
        yield  # pragma: no cover

    monkeypatch.setattr(llm_client, "chat_stream", fake)

    result = coder.run_coding_agent(_job(), tmp_path, tools, max_steps=2, timeout=30)

    assert result["ok"] is False
    assert "模型调用失败" in result["error"]


def test_timeout_is_reported(tmp_path, monkeypatch):
    tools = coding_tools.CodingTools(tmp_path, python_exe="python", secret_values=[])
    times = iter([0.0, 0.0, 100.0, 100.0])
    monkeypatch.setattr(coder.time, "monotonic", lambda: next(times, 1000.0))
    call = {
        "id": "1",
        "name": "list_files",
        "arguments": json.dumps({"pattern": "**/*"}),
    }
    monkeypatch.setattr(llm_client, "chat_stream", _stream(_done([call])))

    result = coder.run_coding_agent(_job(), tmp_path, tools, max_steps=5, timeout=10)

    assert result["ok"] is False
    assert "超时" in result["error"]
