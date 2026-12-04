# -*- coding: utf-8 -*-
"""llm_client 多轮消息与工具调用冒烟测试（企微接入任务 1）。

覆盖：
- chat_stream 纯文本 SSE：事件序列为若干 text + 恰好一个 done；
- chat_stream tool_calls 分片：按 index 累积 id/name/arguments，done 携带聚合结果；
- chat 非流式：返回结构、tools/tool_choice 仅在有值时进入 payload；
- complete_stream 回归：既有流式补全行为不变。

运行：PYTHONPATH=. .venv/Scripts/python.exe Debug/test_llm_chat.py
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from WebAPI import llm_client  # noqa: E402

CFG = {"base_url": "http://fake.local/v1", "api_key": "k", "model": "m"}


class FakeResponse:
    """最小化 requests.Response 替身，供 _post / requests.post 返回。"""

    def __init__(self, *, lines=None, data=None, status=200):
        self.status_code = status
        self._lines = list(lines or [])
        self._data = data
        self.text = json.dumps(data, ensure_ascii=False) if data is not None else ""
        self.encoding = None
        self.closed = False

    def iter_lines(self, chunk_size=512, decode_unicode=False):
        assert chunk_size == 1 and decode_unicode is True
        for line in self._lines:
            yield line

    def json(self):
        return self._data

    def close(self):
        self.closed = True


def sse(obj):
    return "data: " + json.dumps(obj, ensure_ascii=False)


def sse_text_lines():
    """纯文本流：含空行/非 data 行/[DONE]，末 chunk 带 usage。"""
    return [
        "",
        ": keep-alive",
        sse({"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]}),
        sse({"choices": [{"delta": {"content": "你"}}]}),
        sse({"choices": [{"delta": {"content": "好"}}]}),
        sse({
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2},
        }),
        "data: [DONE]",
    ]


def sse_usage_only_lines():
    """usage-only 最终 chunk：choices 为空，仅携带 usage（OpenAI include_usage）。"""
    return [
        sse({"choices": [{"delta": {"content": "ok"}}]}),
        sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        sse({"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}}),
        "data: [DONE]",
    ]


def sse_tool_lines():
    """tool_calls 分片流：index 0 的 name/arguments 跨 chunk 拼接，另起 index 1。"""
    return [
        sse({"choices": [{"delta": {"tool_calls": [{
            "index": 0,
            "id": "call_a",
            "type": "function",
            "function": {"name": "get_", "arguments": '{"co'},
        }]}}]}),
        sse({"choices": [{"delta": {"tool_calls": [{
            "index": 0,
            "function": {"name": "kline", "arguments": 'de": "sh.600000"}'},
        }]}}]}),
        sse({"choices": [{"delta": {"tool_calls": [{
            "index": 1,
            "id": "call_b",
            "function": {"name": "search", "arguments": '{"q": "chan"}'},
        }]}}]}),
        sse({
            "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }),
        "data: [DONE]",
    ]


def collect(gen):
    return list(gen)


def test_chat_stream_text():
    print("== chat_stream 纯文本 ==")
    captured = {}

    def fake_post(cfg, payload, timeout, stream):
        captured.update(cfg=cfg, payload=payload, timeout=timeout, stream=stream)
        return FakeResponse(lines=sse_text_lines())

    orig = llm_client._post
    llm_client._post = fake_post
    try:
        events = collect(llm_client.chat_stream(
            [{"role": "user", "content": "你好"}],
            timeout=9,
            config=CFG,
        ))
    finally:
        llm_client._post = orig

    assert captured["payload"]["messages"] == [{"role": "user", "content": "你好"}]
    assert captured["payload"]["stream"] is True
    assert captured["payload"]["model"] == "m"
    assert "tools" not in captured["payload"]
    assert "tool_choice" not in captured["payload"]
    assert captured["timeout"] == 9
    assert captured["stream"] is True

    assert events == [
        {"type": "text", "text": "你"},
        {"type": "text", "text": "好"},
        {
            "type": "done",
            "finish_reason": "stop",
            "tool_calls": [],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2},
        },
    ]
    assert sum(1 for e in events if e["type"] == "done") == 1
    print("  事件序列与唯一 done 正确")


def test_chat_stream_usage_only_chunk():
    print("== chat_stream usage-only 最终 chunk ==")

    def fake_post(cfg, payload, timeout, stream):
        return FakeResponse(lines=sse_usage_only_lines())

    orig = llm_client._post
    llm_client._post = fake_post
    try:
        events = collect(llm_client.chat_stream(
            [{"role": "user", "content": "hi"}],
            config=CFG,
        ))
    finally:
        llm_client._post = orig

    assert events == [
        {"type": "text", "text": "ok"},
        {
            "type": "done",
            "finish_reason": "stop",
            "tool_calls": [],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1},
        },
    ]
    print("  choices:[] 上的 usage 被保留")


def test_chat_stream_tools():
    print("== chat_stream 工具分片 ==")
    captured = {}

    def fake_post(cfg, payload, timeout, stream):
        captured.update(payload=payload)
        return FakeResponse(lines=sse_tool_lines())

    orig = llm_client._post
    llm_client._post = fake_post
    try:
        tools = [{"type": "function", "function": {"name": "get_kline"}}]
        events = collect(llm_client.chat_stream(
            [{"role": "user", "content": "查K线"}],
            tools=tools,
            tool_choice="auto",
            config=CFG,
        ))
    finally:
        llm_client._post = orig

    assert captured["payload"]["tools"] == tools
    assert captured["payload"]["tool_choice"] == "auto"

    assert [e["type"] for e in events] == ["done"]
    done = events[0]
    assert done["finish_reason"] == "tool_calls"
    assert done["tool_calls"] == [
        {
            "id": "call_a",
            "name": "get_kline",
            "arguments": '{"code": "sh.600000"}',
        },
        {"id": "call_b", "name": "search", "arguments": '{"q": "chan"}'},
    ]
    assert done["usage"] == {"prompt_tokens": 10, "completion_tokens": 5}
    assert sum(1 for e in events if e["type"] == "done") == 1
    print("  tool_calls 按 index 累积正确")


def test_chat_non_stream():
    print("== chat 非流式 ==")
    captured = {}

    def fake_requests_post(url, json=None, headers=None, timeout=None, stream=None):
        captured.update(url=url, payload=json, headers=headers, timeout=timeout, stream=stream)
        return FakeResponse(data={
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "调用工具",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "get_kline",
                            "arguments": '{"code": "sh.600000"}',
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 11, "completion_tokens": 4},
        })

    tools = [{"type": "function", "function": {"name": "get_kline"}}]
    orig = llm_client.requests.post
    llm_client.requests.post = fake_requests_post
    try:
        result = llm_client.chat(
            [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            tools=tools,
            tool_choice={"type": "function", "function": {"name": "get_kline"}},
            timeout=12,
            config=CFG,
        )
    finally:
        llm_client.requests.post = orig

    assert captured["url"] == "http://fake.local/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer k"
    assert captured["timeout"] == (5, 12)
    assert captured["payload"]["messages"] == [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
    ]
    assert captured["payload"]["stream"] is False
    assert captured["payload"]["tools"] == tools
    assert captured["payload"]["tool_choice"] == {
        "type": "function", "function": {"name": "get_kline"},
    }
    assert captured["stream"] is False

    assert result == {
        "content": "调用工具",
        "tool_calls": [{
            "id": "call_1",
            "name": "get_kline",
            "arguments": '{"code": "sh.600000"}',
        }],
        "finish_reason": "tool_calls",
        "usage": {"prompt_tokens": 11, "completion_tokens": 4},
    }
    print("  返回结构与 payload 正确")


def test_chat_no_tools():
    print("== chat 无工具/无 usage ==")

    def fake_requests_post(url, json=None, headers=None, timeout=None, stream=None):
        assert "tools" not in json and "tool_choice" not in json
        return FakeResponse(data={
            "choices": [{"message": {"role": "assistant", "content": "hi"},
                         "finish_reason": "stop"}],
        })

    orig = llm_client.requests.post
    llm_client.requests.post = fake_requests_post
    try:
        result = llm_client.chat([{"role": "user", "content": "hi"}], config=CFG)
    finally:
        llm_client.requests.post = orig

    assert result == {
        "content": "hi",
        "tool_calls": [],
        "finish_reason": "stop",
        "usage": {"prompt_tokens": None, "completion_tokens": None},
    }
    print("  缺省工具与 usage 归一化正确")


def test_complete_stream_regression():
    print("== complete_stream 回归 ==")
    captured = {}

    def fake_post(cfg, payload, timeout, stream):
        captured.update(payload=payload)
        return FakeResponse(lines=sse_text_lines())

    orig = llm_client._post
    llm_client._post = fake_post
    try:
        chunks = collect(llm_client.complete_stream("sys", "prompt", 5, CFG))
    finally:
        llm_client._post = orig

    assert chunks == ["你", "好"]
    assert captured["payload"]["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
    ]
    assert captured["payload"]["stream"] is True
    print("  既有流式行为不变")


def main():
    test_chat_non_stream()
    test_chat_stream_text()
    test_chat_stream_usage_only_chunk()
    test_chat_stream_tools()
    test_chat_no_tools()
    test_complete_stream_regression()
    print("ALL PASS")


if __name__ == "__main__":
    main()
