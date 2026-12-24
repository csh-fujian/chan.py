# -*- coding: utf-8 -*-
"""编码 agent：在隔离工作树里用受限工具循环完成代码改动。

- LLM 走现有 OpenAI 兼容 ``llm_client.chat_stream``（scene="dev_agent"）；
- 工具只有 coding_tools 提供的受限集合，不提供任意 shell；
- 达到步数/时间上限或异常时返回失败结果，由 worker 决定不合并。
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from .. import llm_client
from ..llm_store import resolve_llm_config
from .coding_tools import TOOL_SCHEMAS, CodingTools

log = logging.getLogger("dev_agent.coder")

_SYSTEM_PROMPT = """# Role: 代码修改助手（隔离工作树）

你在一个隔离的 git 工作树中，按用户需求修改项目代码。你不能访问工作树以外的路径，
不能读取 .env、环境变量文件、密钥文件或 Log 目录，也不能执行任意 shell 命令。

## 工具使用
- 先 list_files / search_code / read_file 理解相关代码，再最小化修改。
- 用 write_file 新建/整文件写入，用 replace_text 精确替换（old 必须只出现一次）。
- 用 run_checks 运行固定检查：kind=ci 跑完整 Script/ci_gate.sh；compile/ruff/pytest 可传 targets。
- 完成后必须调用 finish(summary=...)，summary 写清改了什么、跑了哪些检查。
- 不要修改与需求无关的文件；不要编造测试结果；不要读取/输出任何密钥。

## 纪律
- 只改中文/英文代码与必要测试；保持既有代码风格。
- 这是系统受控变更：不能绕过测试、不能删除或弱化既有断言来让测试通过。
- 如果发现需求无法实现或与现有设计冲突，调用 finish 说明原因并保持工作树尽量小。
"""


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def _llm_config() -> dict[str, Any] | None:
    """可选的编码模型覆盖；全部未设置时返回 None（走默认三层解析）。"""
    base_url = os.environ.get("DEV_AGENT_LLM_BASE_URL", "").strip()
    api_key = os.environ.get("DEV_AGENT_LLM_API_KEY", "").strip()
    model = os.environ.get("DEV_AGENT_LLM_MODEL", "").strip()
    if not (base_url or api_key or model):
        return None
    try:
        base = resolve_llm_config() or {}
    except Exception:  # noqa: BLE001
        base = {}
    cfg = dict(base)
    if base_url:
        cfg["base_url"] = base_url
    if api_key:
        cfg["api_key"] = api_key
    if model:
        cfg["model"] = model
    return cfg


def _parse_args(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("工具参数不是 JSON 对象")
    return data


def _normalize_calls(raw_calls: list[dict], step: int) -> list[dict]:
    normalized: list[dict] = []
    for index, call in enumerate(raw_calls or []):
        name = str(call.get("name") or "").strip()
        if not name:
            continue
        arguments = call.get("arguments")
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments or {}, ensure_ascii=False)
        normalized.append(
            {
                "id": str(call.get("id") or f"call_{step}_{index}"),
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        )
    return normalized


def _dispatch(tools: CodingTools, name: str, args: dict) -> str:
    if name == "list_files":
        return tools.list_files(args.get("pattern", "**/*"))
    if name == "search_code":
        return tools.search_code(args.get("pattern", ""), args.get("path", ""))
    if name == "read_file":
        return tools.read_file(
            args.get("path", ""), args.get("start_line", 1), args.get("end_line", 0)
        )
    if name == "write_file":
        return tools.write_file(args.get("path", ""), args.get("content", ""))
    if name == "replace_text":
        return tools.replace_text(
            args.get("path", ""), args.get("old", ""), args.get("new", "")
        )
    if name == "run_checks":
        targets = args.get("targets")
        if targets is not None and not isinstance(targets, list):
            return "错误：targets 必须是数组"
        return tools.run_checks(args.get("kind", ""), targets or [])
    if name == "finish":
        return tools.finish(args.get("summary", ""))
    return f"错误：未知工具「{name}」"


def _chat_once(
    messages: list[dict],
    timeout: float,
    config: dict[str, Any] | None,
) -> tuple[str, list[dict]]:
    content_parts: list[str] = []
    done: dict | None = None
    for event in llm_client.chat_stream(
        messages,
        tools=TOOL_SCHEMAS,
        timeout=max(1.0, timeout),
        scene="dev_agent",
        config=config,
    ):
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "text":
            content_parts.append(str(event.get("text") or ""))
        elif kind == "done":
            done = event
    if done is None:
        raise RuntimeError("模型流未返回 done 事件")
    return "".join(content_parts), list(done.get("tool_calls") or [])


def _truncate(text: str, limit: int = 12000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n……（工具输出过长已截断）"


def run_coding_agent(
    job: dict,
    worktree: Any,
    tools: CodingTools,
    *,
    max_steps: int | None = None,
    timeout: int | None = None,
) -> dict:
    """运行编码循环，返回 ``{"ok", "summary", "error"?, "steps"}``。"""
    max_steps = max_steps or _env_int("DEV_AGENT_MAX_STEPS", 40)
    timeout = timeout or _env_int("DEV_AGENT_TIMEOUT_SECONDS", 1800)
    started = time.monotonic()
    deadline = started + timeout
    messages: list[dict] = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"需求原文：{job.get('request_text') or job.get('title') or ''}\n"
                f"摘要：{job.get('title') or ''}\n"
                f"实施计划：{job.get('plan') or '（未提供）'}\n"
                f"验证方式：{job.get('validation') or '（未提供）'}\n"
                f"工作树：{worktree}\n"
                "请完成后调用 finish(summary=...)。"
            ),
        },
    ]
    config = _llm_config()
    last_text = ""
    for step in range(max_steps):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "ok": False,
                "error": "编码超时（达到 DEV_AGENT_TIMEOUT_SECONDS）",
                "summary": last_text,
                "steps": step,
            }
        try:
            content, raw_calls = _chat_once(
                messages, min(remaining, 300.0), config
            )
        except Exception as e:  # noqa: BLE001
            log.exception("编码 agent 模型调用失败 job=%s", job.get("id"))
            return {
                "ok": False,
                "error": f"模型调用失败：{type(e).__name__}: {e}",
                "summary": last_text,
                "steps": step,
            }
        if content:
            last_text = content
        calls = _normalize_calls(raw_calls, step)
        if not calls:
            return {
                "ok": True,
                "summary": last_text or "模型未提供摘要",
                "steps": step + 1,
            }
        messages.append({"role": "assistant", "content": "", "tool_calls": calls})
        for call in calls:
            name = call["function"]["name"]
            try:
                args = _parse_args(call["function"]["arguments"])
            except Exception as e:  # noqa: BLE001
                result_text = f"错误：工具参数解析失败：{e}"
            else:
                if name == "finish":
                    summary = str(args.get("summary") or last_text or "").strip()
                    tools.finish(summary)
                    return {"ok": True, "summary": summary, "steps": step + 1}
                try:
                    result_text = _dispatch(tools, name, args)
                except Exception as e:  # noqa: BLE001
                    log.exception("编码工具执行失败 job=%s tool=%s", job.get("id"), name)
                    result_text = f"错误：工具执行失败：{type(e).__name__}: {e}"
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": _truncate(result_text),
                }
            )
    return {
        "ok": False,
        "error": f"达到最大步数 {max_steps}，未完成",
        "summary": last_text,
        "steps": max_steps,
    }


__all__ = ["run_coding_agent"]
