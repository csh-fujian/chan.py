# -*- coding: utf-8 -*-
"""
工具循环 runner — 单 agent 的多步函数调用执行器（design §8.3）。

职责与边界：
- 同步执行（由上层放进工作线程）；文本增量通过 `on_delta` 原样回调；
- 每一步调用 `chat_stream`，最多 `MAX_STEPS` 步；
- `done` 携带 tool_calls 时逐个执行：工具必须同时出现在 `spec.tools` 与
  `TOOL_SPECS`，角色需满足 `TOOL_MIN_ROLE`（未列出的按 viewer）；
- `user_role` 只由本模块按函数签名注入，LLM 传入的同名参数一律丢弃；
- 连续两次同类工具异常（含参数解析失败）→ 放弃该工具，追加固定文案收尾；
- 每个工具调用在 ``tool_calls`` 里记录结果摘要与命中的上下文段标题（证据快照，
  由 pipeline 随 assistant 消息落进 ``qa_message.tool_calls``）；
- 整体截止时间从开始计时；超时/异常均返回结构化结果，不向调用方抛异常。

线程模型：本模块完全同步，不碰事件循环；`on_delta` 的线程安全由调用方负责。
"""

import concurrent.futures
import inspect
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .. import llm_client
from .registry import (
    SKILL_ACCESSIBLE_TOOLS,
    SKILL_TOOL_SPECS,
    SUPER_ADMIN_TOOLS,
    TOOL_MIN_ROLE,
    TOOL_SPECS,
    AgentSpec,
)
from .tool_registry import default_registry
from .tools import (
    alert_tools,
    chan_structure,
    chan_watch_tools,
    dev_tools,
    helper,
    market_scan,
    monitor,
    multi_level,
    sentiment,
    signal_outcome,
    skill_tools,
    skills_data,
)

log = logging.getLogger("agents.runner")

# 单次 run_agent 的最大工具循环步数（含最后一次纯文本收尾）
MAX_STEPS = 6

# 固定收尾文案（与任务契约一致，测试写死）
TIMEOUT_TEXT = "这个问题我没想完，稍后再试"
TOOL_ERROR_TEXT = "数据暂时取不到，请稍后再试"
LLM_UNCONFIGURED_TEXT = (
    "当前尚未启用可用的大模型，请在系统设置 → LLM 配置中激活模型"
    "（例如启用 DeepSeek 并确认模型名如 deepseek-chat）后再试。"
)

# 单个工具结果写回 messages 的字符上限，避免异常大输出撑爆上下文
_TOOL_RESULT_MAX_CHARS = 8000

# 证据快照：每个工具调用记录「工具名 + 结果摘要 + 命中的上下文段标题」。
# 这些字段随 ``AgentRunResult.tool_calls`` 由 pipeline 落进 qa_message.tool_calls
# （JSONB），事后可核对「LLM 引用的数字是否来自本次输入」，无需新表。
_EVIDENCE_SUMMARY_CHARS = 240
_SECTION_TITLE_RE = re.compile(r"【[^】]{1,30}】")

_PERMISSION_TEXT = "这个操作需要交易员权限，请联系管理员。"
_TOOL_NOT_ALLOWED_TEXT = "工具「{name}」不在当前能力范围内，已拒绝调用。"
_SUPER_ADMIN_TEXT = "这个操作只允许指定超级管理员（企微 csh）执行。"

# 角色高低（admin 放行一切）
_ROLE_RANK = {"viewer": 0, "trader": 1, "admin": 2}

# 工具名 → Python 可调用对象；测试可按名替换
TOOL_FUNCS: dict[str, Callable[..., Any]] = {
    "search_stock": chan_structure.search_stock,
    "get_chan_structure": chan_structure.get_chan_structure,
    "get_stock_analysis": chan_structure.get_stock_analysis,
    "get_multi_level_structure": multi_level.get_multi_level_structure,
    "query_recent_bsp": market_scan.query_recent_bsp,
    "query_recent_patterns": market_scan.query_recent_patterns,
    "query_signal_outcome": signal_outcome.query_signal_outcome,
    "get_market_sentiment": sentiment.get_market_sentiment,
    "get_money_flow": sentiment.get_money_flow,
    "get_sector_ranking": sentiment.get_sector_ranking,
    "list_watchlist": monitor.list_watchlist,
    "list_monitoring": monitor.list_monitoring,
    "add_watchlist": monitor.add_watchlist,
    "remove_watchlist": monitor.remove_watchlist,
    "get_help": helper.get_help,
    "reset_session": skill_tools.reset_session,
    "list_skills": skill_tools.list_skills,
    "load_skill": skill_tools.load_skill,
    "bind_chan_monitor": chan_watch_tools.bind_chan_monitor,
    "unbind_chan_monitor": chan_watch_tools.unbind_chan_monitor,
    "list_chan_monitors": chan_watch_tools.list_chan_monitors,
    "send_chan_kline_chart": chan_watch_tools.send_chan_kline_chart,
    "get_theme_ebb_context": skills_data.get_theme_ebb_context,
    "get_mainline_and_leaders": skills_data.get_mainline_and_leaders,
    "get_market_regime": skills_data.get_market_regime,
    "create_price_alert": alert_tools.create_price_alert,
    "list_my_alerts": alert_tools.list_my_alerts,
    "delete_alert": alert_tools.delete_alert,
    "set_alert_enabled": alert_tools.set_alert_enabled,
    "propose_code_change": dev_tools.propose_code_change,
    "request_git_push": dev_tools.request_git_push,
}


def _sync_default_registry() -> None:
    """将内置与 SKILL 工具同步注册到统一 ToolRegistry（供 MCP/工具扩展共用）。"""
    skill_set = set(SKILL_ACCESSIBLE_TOOLS)
    for name, fn in TOOL_FUNCS.items():
        schema = TOOL_SPECS.get(name) or SKILL_TOOL_SPECS.get(name)
        if schema is None:
            continue
        min_role = TOOL_MIN_ROLE.get(f"monitor.{name}", TOOL_MIN_ROLE.get(name, "viewer"))
        default_registry.register(
            name,
            schema,
            fn,
            min_role=min_role,
            source="skill" if name in skill_set and name not in ("search_stock",) else "builtin",
            is_skill_tool=name in skill_set,
        )


_sync_default_registry()


def _allowed_tool_names(
    spec: AgentSpec,
    *,
    enable_skills: bool = False,
    is_super_admin: bool = False,
) -> list[str]:
    names = list(spec.tools)
    if enable_skills:
        seen = set(names)
        for extra in SKILL_ACCESSIBLE_TOOLS:
            if extra not in seen:
                names.append(extra)
                seen.add(extra)
        for extra in default_registry.list_skill_tool_names():
            if extra not in seen:
                names.append(extra)
                seen.add(extra)
    if not is_super_admin:
        names = [name for name in names if name not in SUPER_ADMIN_TOOLS]
    return names


@dataclass
class AgentRunResult:
    """一次 agent 运行的最终结果；status ∈ ok / timeout / error。"""

    content: str
    tool_calls: list[dict]
    tokens_in: int
    tokens_out: int
    status: str
    error: Optional[str]


class _DeadlineExceeded(Exception):
    """内部信号：整体截止时间已到。"""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _as_int(value: Any) -> int:
    """usage 字段容错取整；None/非法值按 0。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _truncate(text: str) -> str:
    """工具结果过长时截断，保留明确提示，避免无界上下文。"""
    if len(text) <= _TOOL_RESULT_MAX_CHARS:
        return text
    return text[:_TOOL_RESULT_MAX_CHARS] + "\n……（工具输出过长已截断）"


def _evidence_sections(text: str) -> list[str]:
    """抽取工具结果里的上下文段标题（【市场情绪】【资金流】等），去重保序。"""
    return list(dict.fromkeys(_SECTION_TITLE_RE.findall(str(text or ""))))[:12]


def _evidence_summary(text: str) -> str:
    """工具结果摘要：压缩空白后取前 N 字符；异常大输出不落全文。"""
    compact = " ".join(str(text or "").split())
    if len(compact) <= _EVIDENCE_SUMMARY_CHARS:
        return compact
    return compact[:_EVIDENCE_SUMMARY_CHARS] + "…"


def _safe_delta(on_delta: Callable[[str], None], text: str) -> None:
    """回调文本增量；上层回调异常不应打断模型流。"""
    try:
        on_delta(text)
    except Exception:
        log.exception("on_delta 回调失败，已忽略该增量")


def _required_role(spec: AgentSpec, tool_name: str) -> str:
    """工具最低角色：优先 `<agent>.<tool>` 命名空间键，其次裸工具名。"""
    return (
        TOOL_MIN_ROLE.get(f"{spec.key}.{tool_name}")
        or TOOL_MIN_ROLE.get(tool_name)
        or "viewer"
    )


def _role_allows(user_role: str, required: str) -> bool:
    """当前角色是否达到最低要求；未知角色按 viewer 处理。"""
    current = _ROLE_RANK.get((user_role or "").strip().lower(), 0)
    need = _ROLE_RANK.get((required or "viewer").strip().lower(), 0)
    return current >= need


def _is_timeout_failure(exc: Exception, deadline: float) -> bool:
    """判断异常是否应归入 timeout。

    覆盖三类：
    - 已到达整体 deadline（模型流卡住/工具执行拖到截止后）；
    - 内置 TimeoutError；
    - LLMError 的 cause/context 链里是 requests 的 ReadTimeout/ConnectTimeout
      （该类不是内置 TimeoutError，按类名识别避免额外依赖）。
    """
    if time.monotonic() >= deadline:
        return True
    current: Optional[BaseException] = exc
    for _ in range(8):
        if current is None:
            break
        if isinstance(current, TimeoutError):
            return True
        if "Timeout" in type(current).__name__:
            return True
        nxt = current.__cause__ or current.__context__
        if nxt is current:
            break
        current = nxt
    return False


def _parse_arguments(raw: Any) -> dict:
    """tool_call.arguments → dict；非法 JSON / 非对象抛 ValueError。"""
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("工具参数不是 JSON 对象")
    return data


def _required_role_for(spec: AgentSpec, name: str) -> str:
    if f"{spec.key}.{name}" in TOOL_MIN_ROLE:
        return TOOL_MIN_ROLE[f"{spec.key}.{name}"]
    if name in TOOL_MIN_ROLE:
        return TOOL_MIN_ROLE[name]
    return default_registry.min_role_for(name, "viewer")


def _call_tool(
    spec: AgentSpec,
    name: str,
    raw_arguments: Any,
    user_role: str,
    *,
    user_id: Optional[int] = None,
    enable_skills: bool = False,
    channel: Optional[str] = None,
    wecom_userid: Optional[str] = None,
    session_id: Optional[int] = None,
    is_super_admin: bool = False,
    current_text: str = "",
) -> tuple[str, bool, bool]:
    """
    执行一个工具调用，返回 (结果文本, 是否成功, 是否系统异常)。

    白名单/角色拒绝属于策略失败（ok=False），不计入「同类工具异常」；
    JSON 解析失败与工具抛异常属于系统异常，计入连续错误统计。
    """
    if name in SUPER_ADMIN_TOOLS and not is_super_admin:
        return _SUPER_ADMIN_TEXT, False, False
    allowed_names = set(
        _allowed_tool_names(
            spec, enable_skills=enable_skills, is_super_admin=is_super_admin
        )
    )
    has_schema = name in TOOL_SPECS or default_registry.has(name)
    if name not in allowed_names or not has_schema:
        return _TOOL_NOT_ALLOWED_TEXT.format(name=name), False, False

    required = _required_role_for(spec, name)
    if not _role_allows(user_role, required):
        return _PERMISSION_TEXT, False, False

    try:
        arguments = _parse_arguments(raw_arguments)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return f"工具参数解析失败：{exc}", False, True

    # TOOL_FUNCS 优先（便于测试按名替换），其次走 ToolRegistry（含动态 MCP 工具）
    func = TOOL_FUNCS.get(name)
    if func is None:
        entry = default_registry.get(name)
        func = entry.handler if entry is not None else None
    if func is None:
        return f"工具「{name}」尚未实现。", False, True

    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        signature = None

    _server_only = {
        "user_role",
        "user_id",
        "channel",
        "wecom_userid",
        "session_id",
        "is_super_admin",
        "current_text",
    }
    if signature is None:
        # 无法反射签名的可调用对象：仅传业务参数，绝不透传 LLM 伪造的服务端字段
        kwargs = {key: value for key, value in arguments.items() if key not in _server_only}
        try:
            return str(func(**kwargs)), True, False
        except Exception as exc:
            log.exception("工具执行失败: %s", name)
            return f"工具执行失败：{type(exc).__name__}: {exc}", False, True

    params = signature.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw:
        kwargs = {key: value for key, value in arguments.items() if key not in _server_only}
    else:
        allowed = {
            key
            for key, param in params.items()
            if param.kind
            in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            and key not in _server_only
        }
        kwargs = {key: value for key, value in arguments.items() if key in allowed}
    # 只按函数签名注入服务端身份/上下文，LLM 伪造的同名字段已被上方过滤丢弃
    server_values = {
        "user_role": user_role,
        "channel": channel,
        "wecom_userid": wecom_userid,
        "session_id": session_id,
        "is_super_admin": bool(is_super_admin),
        "current_text": current_text,
    }
    for key, value in server_values.items():
        if key in params:
            kwargs[key] = value
    if "user_id" in params and user_id is not None:
        kwargs["user_id"] = int(user_id)

    try:
        return str(func(**kwargs)), True, False
    except Exception as exc:
        log.exception("工具执行失败: %s", name)
        return f"工具执行失败：{type(exc).__name__}: {exc}", False, True


def _normalize_tool_calls(raw_calls: list[dict], step: int) -> list[dict]:
    """把流式 done 的 tool_calls 规范成 OpenAI assistant 消息格式。"""
    normalized: list[dict] = []
    for index, call in enumerate(raw_calls or []):
        name = str(call.get("name") or "").strip()
        if not name:
            continue
        arguments = call.get("arguments")
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments or {}, ensure_ascii=False)
        call_id = str(call.get("id") or f"call_{step}_{index}")
        normalized.append(
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        )
    return normalized


def _finish(
    parts: list[str],
    tool_meta: list[dict],
    tokens_in: int,
    tokens_out: int,
    status: str = "ok",
    error: Optional[str] = None,
) -> AgentRunResult:
    """组装最终结果；固定收尾句由调用点自行追加到 parts。"""
    return AgentRunResult(
        content="".join(parts).strip(),
        tool_calls=tool_meta,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        status=status,
        error=error,
    )


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def run_agent(
    spec: AgentSpec,
    messages: list[dict],
    user_role: str,
    on_delta: Callable[[str], None],
    timeout: float,
    *,
    user_id: Optional[int] = None,
    enable_skills: bool = False,
    channel: Optional[str] = None,
    wecom_userid: Optional[str] = None,
    session_id: Optional[int] = None,
    is_super_admin: bool = False,
    current_text: str = "",
) -> AgentRunResult:
    """
    跑完一个 agent 的工具循环。

    `messages` 会被原地追加 assistant/tool 消息（与 OpenAI 多轮协议一致），
    调用方可用同一个列表继续后续轮次。任何 LLM/工具失败都转为结构化结果。
    """
    started = time.monotonic()
    deadline = started + max(float(timeout or 0), 0.0)

    parts: list[str] = []
    tool_meta: list[dict] = []
    tokens_in = 0
    tokens_out = 0

    # 连续同类工具异常计数
    error_tool: Optional[str] = None
    error_count = 0

    tool_names = _allowed_tool_names(
        spec, enable_skills=enable_skills, is_super_admin=is_super_admin
    )
    tool_specs = []
    for name in tool_names:
        schema = TOOL_SPECS.get(name) or SKILL_TOOL_SPECS.get(name) or default_registry.schema_for(name)
        if schema is not None:
            tool_specs.append(schema)
    max_steps = 8 if enable_skills else MAX_STEPS

    # 工具的阻塞调用放进单 worker 执行器，用 future.result(timeout=剩余时间) 兜底。
    # 线程无法强杀：真正挂起的工具会留下一个孤儿线程，但 run_agent 不再等待它，
    # 且执行器随本次运行关闭，不会把阻塞转嫁给下一次 agent 调用。
    executor: Optional[concurrent.futures.ThreadPoolExecutor] = None

    try:
        for step in range(max_steps):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _DeadlineExceeded("整体超时")

            stream = llm_client.chat_stream(
                messages,
                tools=tool_specs or None,
                timeout=max(remaining, 0.05),
                scene="agent",
            )

            done: Optional[dict] = None
            for event in stream:
                if time.monotonic() >= deadline:
                    raise _DeadlineExceeded("读取模型流超时")
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "text":
                    text = event.get("text") or ""
                    if text:
                        parts.append(text)
                        _safe_delta(on_delta, text)
                elif kind == "done":
                    done = event

            if done is None:
                raise RuntimeError("模型流未返回 done 事件")

            usage = done.get("usage") or {}
            tokens_in += _as_int(usage.get("prompt_tokens"))
            tokens_out += _as_int(usage.get("completion_tokens"))

            normalized = _normalize_tool_calls(done.get("tool_calls") or [], step)
            if not normalized:
                # 没有工具调用 → 最终回答
                return _finish(parts, tool_meta, tokens_in, tokens_out)

            # 先按 OpenAI 协议追加 assistant 的 tool_calls 消息
            messages.append(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": normalized,
                }
            )

            stop_loop = False
            for call in normalized:
                name = call["function"]["name"]
                call_started = time.monotonic()
                remaining = deadline - call_started
                if remaining <= 0:
                    raise _DeadlineExceeded("工具执行前已到整体截止时间")

                if executor is None:
                    executor = concurrent.futures.ThreadPoolExecutor(
                        max_workers=1,
                        thread_name_prefix=f"agent-tool-{spec.key}",
                    )
                future = executor.submit(
                    _call_tool,
                    spec,
                    name,
                    call["function"]["arguments"],
                    user_role,
                    user_id=user_id,
                    enable_skills=enable_skills,
                    channel=channel,
                    wecom_userid=wecom_userid,
                    session_id=session_id,
                    is_super_admin=is_super_admin,
                    current_text=current_text,
                )
                tool_timed_out = False
                try:
                    result_text, ok, is_error = future.result(timeout=remaining)
                except concurrent.futures.TimeoutError:
                    # 工具超时：不等待孤儿线程，按工具错误收尾
                    future.cancel()
                    log.error("工具执行超时: %s (agent=%s)", name, spec.key)
                    result_text, ok, is_error, tool_timed_out = (
                        TOOL_ERROR_TEXT,
                        False,
                        True,
                        True,
                    )
                elapsed_ms = int(round((time.monotonic() - call_started) * 1000))
                tool_meta.append(
                    {
                        "name": name,
                        "ok": bool(ok),
                        "ms": elapsed_ms,
                        # 证据快照（与 tool_calls 一起持久化到 qa_message.tool_calls）
                        "chars": len(result_text),
                        "summary": _evidence_summary(result_text),
                        "sections": _evidence_sections(result_text),
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": _truncate(result_text),
                    }
                )

                if tool_timed_out:
                    parts.append(TOOL_ERROR_TEXT)
                    _safe_delta(on_delta, TOOL_ERROR_TEXT)
                    stop_loop = True
                elif is_error:
                    if name == error_tool:
                        error_count += 1
                    else:
                        error_tool = name
                        error_count = 1
                    if error_count >= 2:
                        parts.append(TOOL_ERROR_TEXT)
                        _safe_delta(on_delta, TOOL_ERROR_TEXT)
                        stop_loop = True
                else:
                    error_tool = None
                    error_count = 0

                if stop_loop:
                    break

            if stop_loop:
                return _finish(parts, tool_meta, tokens_in, tokens_out)

        # 达到步数上限：强制收尾，避免无休止循环
        parts.append(TIMEOUT_TEXT)
        _safe_delta(on_delta, TIMEOUT_TEXT)
        return _finish(parts, tool_meta, tokens_in, tokens_out)

    except _DeadlineExceeded as exc:
        parts.append(TIMEOUT_TEXT)
        _safe_delta(on_delta, TIMEOUT_TEXT)
        return _finish(
            parts, tool_meta, tokens_in, tokens_out, status="timeout", error=str(exc)
        )
    except Exception as exc:  # LLMError / 断流 / 其他未预期异常
        log.exception("agent 运行失败: %s", getattr(spec, "key", "?"))
        fallback_msg = (
            LLM_UNCONFIGURED_TEXT
            if isinstance(exc, llm_client.LLMError) and "LLM 未配置" in str(exc)
            else TIMEOUT_TEXT
        )
        parts.append(fallback_msg)
        _safe_delta(on_delta, fallback_msg)
        # HTTP 读超时被 llm_client 包成 LLMError；按截止时间与 cause 链判定 timeout
        status = "timeout" if _is_timeout_failure(exc, deadline) else "error"
        return _finish(
            parts,
            tool_meta,
            tokens_in,
            tokens_out,
            status=status,
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        if executor is not None:
            # 不等待可能挂起的工具线程；本次运行的结果已经产出
            executor.shutdown(wait=False, cancel_futures=True)
