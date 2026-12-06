"""LLM 客户端计量：usage 解析、成本计算、场景透传与记录时机（离线）。

全部用例用假的 ``requests.post`` 响应，不触网、不触库；``record`` 与
``budget_exceeded`` 均为替身，验证客户端只负责"何时记、记什么"。
"""

from __future__ import annotations

import json

import pytest

from WebAPI import llm_client, llm_usage_store


class FakeResponse:
    """最小 requests.Response 替身：JSON 或 SSE 行两种消费方式。"""

    def __init__(self, payload=None, lines=None, status_code: int = 200):
        self._payload = payload
        self._lines = list(lines or [])
        self.status_code = status_code
        self.encoding = None
        self.text = json.dumps(payload, ensure_ascii=False) if payload is not None else ""
        self.closed = False

    def json(self):
        return self._payload

    def iter_lines(self, chunk_size=1, decode_unicode=False):
        yield from self._lines

    def close(self):
        self.closed = True


def _sse(*objects) -> list[str]:
    return [f"data: {json.dumps(obj, ensure_ascii=False)}" for obj in objects] + [
        "data: [DONE]"
    ]


CFG = {
    "base_url": "http://llm.test",
    "api_key": "k",
    "model": "m-1",
    "provider": "preset-a",
}


@pytest.fixture
def recorded(monkeypatch):
    """捕获 record 调用；预算不超；单价 2/4 元每千 token。"""
    calls: list[dict] = []
    monkeypatch.setattr(llm_usage_store, "record", lambda **kw: calls.append(kw))
    monkeypatch.setattr(llm_usage_store, "budget_exceeded", lambda: False)
    monkeypatch.setenv("LLM_PRICE_INPUT_PER_1K", "2")
    monkeypatch.setenv("LLM_PRICE_OUTPUT_PER_1K", "4")
    return calls


def _install_post(monkeypatch, response):
    posts: list[dict] = []

    def fake_post(url, **kwargs):
        posts.append({"url": url, **kwargs})
        return response

    monkeypatch.setattr(llm_client.requests, "post", fake_post)
    return posts


# ---------------------------------------------------------------- 非流式


def test_complete_records_scene_provider_tokens_latency_and_cost(
    monkeypatch, recorded
):
    response = FakeResponse(
        {
            "choices": [{"message": {"content": " hi "}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }
    )
    posts = _install_post(monkeypatch, response)

    assert llm_client.complete("sys", "prompt", 5, config=CFG, scene="qa") == "hi"

    assert len(posts) == 1
    assert len(recorded) == 1
    record = recorded[0]
    assert record["scene"] == "qa"
    assert record["provider"] == "preset-a"
    assert record["model"] == "m-1"
    assert record["prompt_tokens"] == 100
    assert record["completion_tokens"] == 50
    assert isinstance(record["latency_ms"], int) and record["latency_ms"] >= 0
    # 100/1000*2 + 50/1000*4 = 0.4
    assert record["cost"] == pytest.approx(0.4)


def test_complete_without_usage_records_none_tokens_and_cost(monkeypatch, recorded):
    response = FakeResponse({"choices": [{"message": {"content": "ok"}}]})
    _install_post(monkeypatch, response)

    assert llm_client.complete("", "p", 5, config=CFG, scene="review") == "ok"

    assert len(recorded) == 1
    record = recorded[0]
    assert record["scene"] == "review"
    assert record["prompt_tokens"] is None
    assert record["completion_tokens"] is None
    assert record["cost"] is None


def test_complete_records_once_on_http_error(monkeypatch, recorded):
    response = FakeResponse({"error": "boom"}, status_code=500)
    _install_post(monkeypatch, response)

    with pytest.raises(llm_client.LLMError, match="HTTP 500"):
        llm_client.complete("", "p", 5, config=CFG, scene="qa")

    assert len(recorded) == 1
    assert recorded[0]["prompt_tokens"] is None
    assert recorded[0]["cost"] is None
    assert response.closed is True


def test_scene_defaults_to_none_for_backward_compatibility(monkeypatch, recorded):
    response = FakeResponse(
        {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
    )
    _install_post(monkeypatch, response)

    llm_client.complete("", "p", 5, config=CFG)

    assert recorded[0]["scene"] is None


# ---------------------------------------------------------------- 流式


def test_complete_stream_captures_usage_from_final_chunk(monkeypatch, recorded):
    response = FakeResponse(
        lines=_sse(
            {"choices": [{"delta": {"content": "你"}}]},
            {"choices": [{"delta": {"content": "好"}}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        )
    )
    posts = _install_post(monkeypatch, response)

    chunks = list(
        llm_client.complete_stream("sys", "p", 5, config=CFG, scene="qa")
    )

    assert chunks == ["你", "好"]
    # 不主动添加 stream_options（供应商未承诺支持）。
    assert "stream_options" not in posts[0]["json"]
    assert len(recorded) == 1
    record = recorded[0]
    assert record["prompt_tokens"] == 10
    assert record["completion_tokens"] == 5
    # 10/1000*2 + 5/1000*4 = 0.04
    assert record["cost"] == pytest.approx(0.04)
    assert response.closed is True


def test_complete_stream_without_usage_records_none_tokens(monkeypatch, recorded):
    response = FakeResponse(lines=_sse({"choices": [{"delta": {"content": "a"}}]}))
    _install_post(monkeypatch, response)

    assert list(llm_client.complete_stream("", "p", 5, config=CFG)) == ["a"]

    assert recorded[0]["prompt_tokens"] is None
    assert recorded[0]["cost"] is None


# ---------------------------------------------------------------- Agent 多轮


def test_chat_records_usage(monkeypatch, recorded):
    response = FakeResponse(
        {
            "choices": [
                {
                    "message": {"content": "answer", "tool_calls": []},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        }
    )
    _install_post(monkeypatch, response)

    result = llm_client.chat(
        [{"role": "user", "content": "hi"}], timeout=5, config=CFG, scene="agent"
    )

    assert result["content"] == "answer"
    record = recorded[0]
    assert record["scene"] == "agent"
    assert record["prompt_tokens"] == 20
    assert record["cost"] == pytest.approx(20 / 1000 * 2 + 10 / 1000 * 4)


def test_chat_stream_records_usage_from_done_chunk(monkeypatch, recorded):
    response = FakeResponse(
        lines=_sse(
            {"choices": [{"delta": {"content": "x"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}},
        )
    )
    _install_post(monkeypatch, response)

    events = list(
        llm_client.chat_stream(
            [{"role": "user", "content": "hi"}], timeout=5, config=CFG, scene="agent"
        )
    )

    assert [e["type"] for e in events] == ["text", "done"]
    assert events[-1]["usage"] == {"prompt_tokens": 7, "completion_tokens": 3}
    record = recorded[0]
    assert record["prompt_tokens"] == 7
    assert record["cost"] == pytest.approx(7 / 1000 * 2 + 3 / 1000 * 4)


# ---------------------------------------------------------------- 预算闸门


def _fail_post(monkeypatch):
    posts: list[int] = []

    def fake_post(*args, **kwargs):
        posts.append(1)
        raise AssertionError("预算超限不应发起请求")

    monkeypatch.setattr(llm_client.requests, "post", fake_post)
    return posts


def test_budget_exceeded_blocks_complete_before_request(monkeypatch):
    monkeypatch.setattr(llm_usage_store, "budget_exceeded", lambda: True)
    posts = _fail_post(monkeypatch)

    with pytest.raises(llm_client.LLMError, match="月度预算已用尽"):
        llm_client.complete("", "p", 5, config=CFG)

    assert posts == []


def test_budget_exceeded_blocks_chat_before_request(monkeypatch):
    monkeypatch.setattr(llm_usage_store, "budget_exceeded", lambda: True)
    posts = _fail_post(monkeypatch)

    with pytest.raises(llm_client.LLMError, match="月度预算已用尽"):
        llm_client.chat([{"role": "user", "content": "hi"}], timeout=5, config=CFG)

    assert posts == []


def test_budget_exceeded_blocks_streams_before_request(monkeypatch):
    monkeypatch.setattr(llm_usage_store, "budget_exceeded", lambda: True)
    posts = _fail_post(monkeypatch)

    with pytest.raises(llm_client.LLMError, match="月度预算已用尽"):
        list(llm_client.complete_stream("", "p", 5, config=CFG))
    with pytest.raises(llm_client.LLMError, match="月度预算已用尽"):
        list(llm_client.chat_stream([{"role": "user", "content": "hi"}], timeout=5, config=CFG))

    assert posts == []


def test_budget_exceeded_never_raises_when_store_is_down(monkeypatch, recorded):
    """预算探测自身异常时放行（静默降级，不阻断 LLM）。"""

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(llm_usage_store, "budget_exceeded", boom)
    response = FakeResponse({"choices": [{"message": {"content": "ok"}}]})
    _install_post(monkeypatch, response)

    assert llm_client.complete("", "p", 5, config=CFG) == "ok"
