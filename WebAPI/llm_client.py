# -*- coding: utf-8 -*-
"""
LLM 客户端 — OpenAI 兼容 /chat/completions（kline-page-change design D5/D8.1）。

仅依赖 requests（不引入 openai/httpx SDK）。
- complete(system, prompt, timeout, scene=None) -> str            非流式，供测试连接与内部调用
- complete_stream(system, prompt, timeout, scene=None) -> Iterator[str]   流式增量，ask SSE 消费
- chat(messages, tools, tool_choice, scene=None) -> dict          多轮非流式，供 Agent 工具调用
- chat_stream(messages, tools, tool_choice, scene=None) -> Iterator[dict] 多轮流式事件（见函数文档）

每次调用（含失败）在 finally 中向 ``llm_usage_store`` 落一条用量：scene/provider/
model、prompt/completion tokens（供应商未返回时 None）、latency_ms 与按
``LLM_PRICE_*`` 计算的成本；请求前若 ``budget_exceeded()`` 为真则直接抛
``LLMError("LLM 月度预算已用尽")``，不发请求。``scene`` 默认 None，旧调用保持不变。

config 参数可选（扩展自 design 的 3 参签名）：传入 {base_url, api_key, model} 可指定
预设/临时配置（测试连接的 id/字段分支）；缺省走 llm_store.resolve_llm_config() 三层解析。
timeout 用 requests 的 timeout=(5, N) 传入，N 为读超时（流式时即块间空闲超时），
底层读超时/连接失败视为中断，抛 LLMError 交给上层发 error 事件。
"""

import json
import logging
import os
import time
from typing import Any, Iterator, Optional

import requests

from . import llm_usage_store
from .config import get_llm_usage_config
from .llm_store import resolve_llm_config

log = logging.getLogger("llm.client")


class LLMError(Exception):
    """LLM 调用失败（含供应商错误原文）。"""


def _require_config(config: Optional[dict[str, Any]]) -> dict[str, Any]:
    """取调用配置：显式 config 优先，否则走三层解析；均无抛 LLMError。"""
    if config is not None:
        return config
    resolved = resolve_llm_config()
    if resolved is None:
        raise LLMError("LLM 未配置")
    return resolved


def _chat_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/chat/completions"


def _headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _messages(system: str, prompt: str) -> list[dict[str, str]]:
    msgs: list[dict[str, str]] = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})
    return msgs


def _post(cfg: dict[str, Any], payload: dict[str, Any], timeout: float, stream: bool):
    """发起 /chat/completions 请求，HTTP 非 200 / 网络失败抛 LLMError。"""
    try:
        resp = requests.post(
            _chat_url(cfg["base_url"]),
            json=payload,
            headers=_headers(cfg.get("api_key", "")),
            timeout=(5, timeout),
            stream=stream,
        )
    except requests.RequestException as e:
        raise LLMError(f"LLM 请求失败: {e}") from e
    if resp.status_code != 200:
        detail = resp.text[:500]
        resp.close()
        raise LLMError(f"LLM 返回 HTTP {resp.status_code}: {detail}")
    # SSE/JSON 均为 UTF-8；requests 对 text/* 默认 ISO-8859-1，需显式指定
    resp.encoding = "utf-8"
    return resp


def _as_int(value: Any) -> Optional[int]:
    """尽量把 usage 数值转 int；不可转（含 NaN/inf）返回 None。"""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _usage_dict(raw: Any) -> dict[str, Optional[int]]:
    """归一化 usage：仅保留 prompt/completion_tokens（尽量转 int），缺失 None。"""
    if not isinstance(raw, dict):
        return {"prompt_tokens": None, "completion_tokens": None}
    return {
        "prompt_tokens": _as_int(raw.get("prompt_tokens")),
        "completion_tokens": _as_int(raw.get("completion_tokens")),
    }


def _empty_usage() -> dict[str, Optional[int]]:
    return {"prompt_tokens": None, "completion_tokens": None}


def _stream_include_usage() -> bool:
    """流式请求是否显式索要 usage（``LLM_STREAM_INCLUDE_USAGE``，默认开）。"""
    value = os.environ.get("LLM_STREAM_INCLUDE_USAGE", "1")
    return str(value).strip().lower() not in ("0", "false", "off", "no")


def _stream_options_unsupported(exc: "LLMError") -> bool:
    """流式请求是否应去掉 ``stream_options`` 重试。

    只要供应商返回 HTTP 400 就重试一次（不同兼容实现报错文案各异，可能完全
    不提 ``stream_options``）；仍然 400 则把第二次错误抛给上层。
    """
    return "http 400" in str(exc or "").lower()


def _estimate_usage(
    prompt_text: str, completion_text: str
) -> dict[str, Optional[int]]:
    """无 usage 时的保守估算：4 字符≈1 token，至少 1，保证成本可计。"""
    return {
        "prompt_tokens": max(1, len(str(prompt_text or "")) // 4),
        "completion_tokens": max(1, len(str(completion_text or "")) // 4),
    }


def _fill_missing_usage(
    usage: dict[str, Optional[int]], prompt_text: str, completion_text: str
) -> dict[str, Optional[int]]:
    """缺失的 tokens 用估算补齐；已有精确值保持不变。"""
    estimate = _estimate_usage(prompt_text, completion_text)
    return {
        "prompt_tokens": (
            usage.get("prompt_tokens")
            if usage.get("prompt_tokens") is not None
            else estimate["prompt_tokens"]
        ),
        "completion_tokens": (
            usage.get("completion_tokens")
            if usage.get("completion_tokens") is not None
            else estimate["completion_tokens"]
        ),
    }


def _post_stream(cfg: dict[str, Any], payload: dict[str, Any], timeout: float):
    """发起流式请求；默认带 ``stream_options.include_usage``，不支持时重试一次。"""
    include = _stream_include_usage()
    body = payload
    if include:
        body = {**payload, "stream_options": {"include_usage": True}}
    try:
        return _post(cfg, body, timeout, stream=True)
    except LLMError as exc:
        if include and _stream_options_unsupported(exc):
            log.info("供应商不支持 stream_options，去掉后重试一次")
            return _post(cfg, payload, timeout, stream=True)
        raise


def _provider_name(cfg: dict[str, Any]) -> str:
    """用量里的供应商标识：预设名优先，env 兜底为 "env"，临时配置可能为空。"""
    return str(cfg.get("provider") or cfg.get("name") or cfg.get("source") or "")


def _cost_from_usage(usage: dict[str, Optional[int]]) -> Optional[float]:
    """按每千 token 单价计算成本；tokens 全缺失时返回 None（未知，不是 0）。"""
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if prompt is None and completion is None:
        return None
    prices = get_llm_usage_config()
    return (
        int(prompt or 0) / 1000.0 * prices["price_input_per_1k"]
        + int(completion or 0) / 1000.0 * prices["price_output_per_1k"]
    )


def _budget_blocked() -> bool:
    """预算是否已用尽；探测失败放行（计量不影响可用性）。

    测试连接（``scene="test"``）不设闸门：预算用尽时管理员仍需能验证供应商。
    """
    try:
        return llm_usage_store.budget_exceeded()
    except Exception as e:  # noqa: BLE001 - 计量不影响可用性
        log.warning("LLM 预算探测异常（放行）: %s", e)
        return False


def _record_usage(
    scene: Optional[str],
    cfg: dict[str, Any],
    usage: dict[str, Optional[int]],
    started: float,
    blocked: bool = False,
) -> None:
    """在调用结束（含失败/预算拦截）时落一条用量；任何异常都不得影响主流程。"""
    try:
        latency_ms = 0 if blocked else max(0, int((time.monotonic() - started) * 1000))
        try:
            cost = _cost_from_usage(usage)
        except Exception as e:  # noqa: BLE001 - 成本算不出时整条按未知记录
            log.warning("LLM 成本计算失败（按未知记录）: %s", e)
            usage = _empty_usage()
            cost = None
        llm_usage_store.record(
            scene=scene,
            provider=_provider_name(cfg),
            model=str(cfg.get("model") or ""),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            latency_ms=latency_ms,
            cost=cost,
        )
    except Exception as e:  # noqa: BLE001 - 计量失败静默
        log.warning("LLM 用量记录失败（忽略）: %s", e)


def _tool_call_list(raw: Any) -> list[dict[str, str]]:
    """把非流式 message.tool_calls 归一化为 [{id, name, arguments}]。"""
    result: list[dict[str, str]] = []
    for tc in raw or []:
        fn = tc.get("function") or {}
        result.append(
            {
                "id": tc.get("id") or "",
                "name": fn.get("name") or "",
                "arguments": fn.get("arguments") or "",
            }
        )
    return result


def chat(
    messages: list[dict[str, Any]],
    tools: Optional[list[dict[str, Any]]] = None,
    timeout: float = 60,
    config: Optional[dict[str, Any]] = None,
    tool_choice: Optional[dict[str, Any] | str] = None,
    scene: Optional[str] = None,
) -> dict[str, Any]:
    """多轮非流式对话，支持工具定义（OpenAI 兼容 /chat/completions）。

    messages 由调用方构造并原样发送（含历史与 tool 角色），本函数不改写。
    返回 {"content": str, "tool_calls": [{id, name, arguments}],
          "finish_reason": str, "usage": {prompt_tokens, completion_tokens}}；
    无工具调用时 tool_calls=[]；usage 缺失时两个字段均为 None。
    ``scene`` 仅用于用量归因（默认 None，保持旧调用兼容）。
    """
    cfg = _require_config(config)
    payload: dict[str, Any] = {
        "model": cfg["model"],
        "messages": messages,
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    started = time.monotonic()
    usage = _empty_usage()
    blocked = scene != "test" and _budget_blocked()
    try:
        if blocked:
            raise LLMError("LLM 月度预算已用尽")
        resp = _post(cfg, payload, timeout, stream=False)
        try:
            data = resp.json()
            usage = _usage_dict(data.get("usage"))
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            return {
                "content": message.get("content") or "",
                "tool_calls": _tool_call_list(message.get("tool_calls")),
                "finish_reason": choice.get("finish_reason") or "",
                "usage": usage,
            }
        except Exception as e:
            raise LLMError(f"LLM 响应解析失败: {e}") from e
        finally:
            resp.close()
    finally:
        _record_usage(scene, cfg, usage, started, blocked=blocked)


def chat_stream(
    messages: list[dict[str, Any]],
    tools: Optional[list[dict[str, Any]]] = None,
    timeout: float = 60,
    config: Optional[dict[str, Any]] = None,
    tool_choice: Optional[dict[str, Any] | str] = None,
    scene: Optional[str] = None,
) -> Iterator[dict[str, Any]]:
    """多轮流式对话，按顺序 yield 事件：

    - {"type": "text", "text": str}：文本增量（可有多个，空增量不产出）；
    - 流末恰好一个 {"type": "done", "finish_reason": str,
      "tool_calls": [{id, name, arguments}], "usage": {...}}。

    tool_calls 按 delta 的 index 累积：name/arguments 逐片拼接，id 取首片；
    完成后按 index 升序输出。usage 取流中最后一个携带 usage 的 chunk，
    缺失时 {"prompt_tokens": None, "completion_tokens": None}。
    """
    cfg = _require_config(config)
    payload: dict[str, Any] = {
        "model": cfg["model"],
        "messages": messages,
        "stream": True,
    }
    if tools:
        payload["tools"] = tools
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice

    started = time.monotonic()
    blocked = scene != "test" and _budget_blocked()
    tool_calls: dict[int, dict[str, str]] = {}
    finish_reason = ""
    usage_raw: Any = None
    collected: list[str] = []
    prompt_text = "".join(
        str(message.get("content") or "")
        for message in (messages or [])
        if isinstance(message, dict)
    )
    try:
        if blocked:
            raise LLMError("LLM 月度预算已用尽")
        resp = _post_stream(cfg, payload, timeout)
        try:
            for line in resp.iter_lines(chunk_size=1, decode_unicode=True):
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                # usage 可能出现在 choices 为空的最终 chunk（OpenAI include_usage），
                # 必须在空 choices 早退之前捕获
                if "usage" in obj:
                    usage_raw = obj["usage"]
                choices = obj.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.get("delta") or {}

                text = delta.get("content")
                if text:
                    collected.append(text)
                    yield {"type": "text", "text": text}

                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index") or 0
                    slot = tool_calls.setdefault(
                        idx, {"id": "", "name": "", "arguments": ""}
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["arguments"] += fn["arguments"]

                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
        except requests.RequestException as e:
            # 读超时/连接中断：视为生成中断，交给上层发 error
            raise LLMError(f"LLM 流式中断: {e}") from e
        finally:
            resp.close()

        yield {
            "type": "done",
            "finish_reason": finish_reason,
            "tool_calls": [tool_calls[i] for i in sorted(tool_calls)],
            "usage": _usage_dict(usage_raw),
        }
    finally:
        final_usage = _usage_dict(usage_raw)
        if not blocked:
            final_usage = _fill_missing_usage(
                final_usage, prompt_text, "".join(collected)
            )
        _record_usage(scene, cfg, final_usage, started, blocked=blocked)


def complete(
    system: str,
    prompt: str,
    timeout: float,
    config: Optional[dict[str, Any]] = None,
    scene: Optional[str] = None,
) -> str:
    """非流式补全，返回完整回答文本。``scene`` 仅用于用量归因。"""
    cfg = _require_config(config)
    payload = {
        "model": cfg["model"],
        "messages": _messages(system, prompt),
        "stream": False,
    }
    started = time.monotonic()
    usage = _empty_usage()
    blocked = scene != "test" and _budget_blocked()
    try:
        if blocked:
            raise LLMError("LLM 月度预算已用尽")
        resp = _post(cfg, payload, timeout, stream=False)
        try:
            data = resp.json()
            usage = _usage_dict(data.get("usage"))
            return (data["choices"][0]["message"]["content"] or "").strip()
        except Exception as e:
            raise LLMError(f"LLM 响应解析失败: {e}") from e
        finally:
            resp.close()
    finally:
        _record_usage(scene, cfg, usage, started, blocked=blocked)


def complete_stream(
    system: str,
    prompt: str,
    timeout: float,
    config: Optional[dict[str, Any]] = None,
    scene: Optional[str] = None,
) -> Iterator[str]:
    """流式补全，逐段 yield 增量文本（OpenAI 兼容 SSE：data: {...} / data: [DONE]）。

    默认请求 ``stream_options={"include_usage": true}`` 以拿到末块 usage；供应
    商返回 400 且提示不认识该参数时自动去掉重试一次。若最终仍无 usage，按
    ``max(1, len(prompt)//4)`` 与 ``max(1, len(回答)//4)`` 估算后计量，保证
    流式调用也计入预算。
    """
    cfg = _require_config(config)
    payload = {
        "model": cfg["model"],
        "messages": _messages(system, prompt),
        "stream": True,
    }
    started = time.monotonic()
    blocked = scene != "test" and _budget_blocked()
    usage_raw: Any = None
    collected: list[str] = []
    try:
        if blocked:
            raise LLMError("LLM 月度预算已用尽")
        resp = _post_stream(cfg, payload, timeout)
        try:
            # chunk_size=1：小增量不被 512 默认缓冲卡住（close-delimited 响应下 read(amt)
            # 会阻塞到攒满 amt 字节），保证「边生成边发」的实时性
            for line in resp.iter_lines(chunk_size=1, decode_unicode=True):
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                # usage 可能出现在 choices 为空的末块，须在空 choices 早退前捕获
                if "usage" in obj:
                    usage_raw = obj["usage"]
                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                text = delta.get("content")
                if text:
                    collected.append(text)
                    yield text
        except requests.RequestException as e:
            # 读超时/连接中断：视为生成中断，交给上层发 error
            raise LLMError(f"LLM 流式中断: {e}") from e
        finally:
            resp.close()
    finally:
        final_usage = _usage_dict(usage_raw)
        if not blocked:
            final_usage = _fill_missing_usage(
                final_usage, prompt, "".join(collected)
            )
        _record_usage(scene, cfg, final_usage, started, blocked=blocked)
