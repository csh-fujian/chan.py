# -*- coding: utf-8 -*-
"""
企微问答异步管线 — 路由 → agent 工具循环 → 落库（design §8.3）。

调用方（企微回调 / Web `/api/agent/ask`）把同步阻塞的 LLM 与 DB 调用丢进
`asyncio.to_thread`，本模块负责：
- 读取会话历史并调用 `route`；
- clarify / disabled 分支不跑 agent，直接落一条 assistant 行；
- 用模块级 `asyncio.Semaphore` 限制全局 LLM 并发；
- 用「线程 → call_soon_threadsafe → asyncio.Queue → 异步消费任务」桥接
  文本增量，保证 on_delta 收到顺序一致、不丢增量；
- 无论路由/LLM/工具失败，都落库并返回 `{"message", "route"}`，不向调用方抛。

线程安全：worker 线程只通过 `call_soon_threadsafe` 触碰事件循环；队列的
消费与 `on_delta` 调用全部固定在事件循环线程内串行执行。
"""

import asyncio
import inspect
import logging
import os
import time
from typing import Any, Awaitable, Callable, Optional

from ..wecom import session_store
from ..wecom import settings as wecom_settings
from ..dev_agent import flow as dev_flow
from ..dev_agent import job_store
from ..dev_agent import policy as dev_policy
from . import context, skill_loader
from .registry import effective_agents
from .router import RouteResult, route
from .runner import TIMEOUT_TEXT, AgentRunResult, run_agent

log = logging.getLogger("agents.pipeline")

AsyncOnDelta = Callable[[str], Awaitable[None]]


def _concurrency() -> int:
    """LLM 并发闸大小；非法环境变量回退 4，至少为 1。"""
    try:
        value = int(os.environ.get("WECOM_LLM_CONCURRENCY", "4"))
    except (TypeError, ValueError):
        value = 4
    return max(value, 1)


# 模块级并发闸：企微与 Web 问答共用（跨事件循环复用，Python 3.10+ 惰性绑定）
_SEMAPHORE = asyncio.Semaphore(_concurrency())

# 增量队列结束哨兵
_SENTINEL = object()

# 路由目标被禁用时的固定文案
_DISABLED_TEXT = "这个能力暂时关闭了"


# ---------------------------------------------------------------------------
# 历史与落库辅助
# ---------------------------------------------------------------------------

def _load_history(session_id: Any, text: str, max_turns: int) -> list[dict]:
    """读取会话中最近若干轮 user/assistant；当前用户消息若已落库则去重。"""
    if not session_id:
        return []
    try:
        rows = session_store.list_messages(session_id)
    except Exception:
        log.exception("读取会话历史失败: session=%s", session_id)
        return []

    history: list[dict] = []
    for row in rows:
        role = row.get("role")
        content = row.get("content")
        if role not in ("user", "assistant") or not content:
            continue
        history.append({"role": role, "content": content})

    # handler 约定先落用户消息再跑 agent：构造上下文/路由时去掉末尾重复问题
    if history and history[-1]["role"] == "user" and history[-1]["content"] == text:
        history.pop()

    if max_turns <= 0:
        return []
    return history[-max_turns * 2 :]


def _load_history_sync(session_id: Any, text: str) -> list[dict]:
    """在线程中读取历史并在同一线程内读设置，避免阻塞事件循环。"""
    return _load_history(session_id, text, context.max_history_turns())


def _entities(route_result: RouteResult) -> dict:
    """落库实体；固定含 code/period 两键（可为 None）。"""
    return {"code": route_result.code, "period": route_result.period}


def _persist(
    session_id: Any,
    user_id: Any,
    channel: str,
    *,
    content: str,
    agent: Optional[str],
    intent: Optional[str],
    confidence: Optional[float],
    entities: Optional[dict],
    tool_calls: Optional[list],
    tokens_in: Optional[int],
    tokens_out: Optional[int],
    latency_ms: int,
    status: str,
    error: Optional[str],
) -> dict:
    """落一条 assistant 行；DB 异常不应让调用方拿到异常。"""
    if not session_id:
        log.error("缺少 session_id，无法落库 assistant 消息")
        return {
            "role": "assistant",
            "content": content,
            "agent": agent,
            "intent": intent,
            "status": status,
            "error": error,
        }
    try:
        return session_store.append_assistant_message(
            session_id,
            user_id,
            channel,
            content,
            agent,
            intent,
            confidence,
            entities,
            tool_calls,
            tokens_in,
            tokens_out,
            latency_ms,
            status,
            error,
            None,
        )
    except Exception:
        log.exception("assistant 消息落库失败: session=%s", session_id)
        return {
            "role": "assistant",
            "content": content,
            "agent": agent,
            "intent": intent,
            "status": status,
            "error": error,
        }


def _touch(session_id: Any, route_result: RouteResult) -> None:
    """刷新会话活跃时间，并在有实体时更新 last_code/last_period。"""
    if not session_id:
        return
    try:
        session_store.touch_session(
            session_id,
            last_code=route_result.code,
            last_period=route_result.period,
        )
    except Exception:
        log.exception("刷新会话失败: session=%s", session_id)


# 设置缺失/非法时的硬回退（与前端的「LLM 超时必须填数值」约定配套）
_DEFAULT_LLM_TIMEOUT = 180.0


def _llm_timeout(user: dict, role: str) -> float:
    """按角色取 LLM 超时；设置不可用或为 null 时回退 180 秒。

    前端已不再提供 llm_timeout「不限」选项；若旧数据/绕过前端写入 null，
    这里按文档化的硬回退处理并留 warning，避免静默变成 90 秒。
    """
    try:
        is_admin = bool(user.get("is_admin")) or role == "admin"
        limit = wecom_settings.role_limit(role, is_admin) or {}
        value = limit.get("llm_timeout")
        if value is None:
            log.warning("角色 %s 的 llm_timeout 为空，回退 %s 秒", role, _DEFAULT_LLM_TIMEOUT)
            return _DEFAULT_LLM_TIMEOUT
        return float(value)
    except Exception:
        log.warning("读取 llm_timeout 失败，使用默认 %s 秒", _DEFAULT_LLM_TIMEOUT)
        return _DEFAULT_LLM_TIMEOUT


# ---------------------------------------------------------------------------
# 增量桥接
# ---------------------------------------------------------------------------

async def _drain(queue: "asyncio.Queue", on_delta: AsyncOnDelta) -> None:
    """事件循环内串行消费增量，保证顺序；回调异常只记录不中断。"""
    while True:
        item = await queue.get()
        if item is _SENTINEL:
            return
        try:
            result = on_delta(item)  # type: ignore[arg-type]
            if inspect.isawaitable(result):
                await result
        except Exception:
            log.exception("on_delta 回调失败，已忽略该增量")


async def _emit_final(on_delta: AsyncOnDelta, content: str) -> None:
    """把固定收尾文案也交给 on_delta，避免落库了但用户看不到。

    回调异常只记录，绝不能反过来打断管线/落库。
    """
    if not content:
        return
    try:
        result = on_delta(content)  # type: ignore[arg-type]
        if inspect.isawaitable(result):
            await result
    except Exception:
        log.exception("on_delta 回调失败，固定收尾文案未送达")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

async def run(user: dict, session: dict, text: str, on_delta: AsyncOnDelta) -> dict:
    """
    跑完一条问答并落库。

    返回 `{"message": assistant_message_dict, "route": RouteResult}`；
    clarify / disabled / 路由异常 / LLM 异常都走同一返回契约。
    """
    started = time.monotonic()
    user = user or {}
    session = session or {}

    session_id = session.get("id")
    user_id = user.get("id") or session.get("user_id")
    channel = session.get("channel") or "wecom"
    role = str(user.get("role") or "viewer")
    is_super_admin = dev_policy.is_super_admin(user, channel)

    def elapsed_ms() -> int:
        return int(round((time.monotonic() - started) * 1000))

    history = await asyncio.to_thread(_load_history_sync, session_id, text)

    # ---- 确定性确认拦截（仅企微超级管理员）----
    # 必须在路由/大模型之前：确认/取消不交给模型猜。
    try:
        dev_result = await asyncio.to_thread(
            dev_flow.maybe_handle_confirmation, user, session, text
        )
    except Exception:
        log.exception("代码任务确认拦截异常 session=%s", session_id)
        dev_result = None
    if dev_result:
        content = str(dev_result.get("content") or "")
        route_result = RouteResult(agent_key="dev", confidence=1.0)
        message = await asyncio.to_thread(
            _persist,
            session_id,
            user_id,
            channel,
            content=content,
            agent=dev_result.get("agent") or "dev",
            intent=dev_result.get("intent") or "dev_confirm",
            confidence=1.0,
            entities=_entities(route_result),
            tool_calls=None,
            tokens_in=None,
            tokens_out=None,
            latency_ms=elapsed_ms(),
            status=str(dev_result.get("status") or "ok"),
            error=None,
        )
        await _emit_final(on_delta, content)
        await asyncio.to_thread(_touch, session_id, route_result)
        return {"message": message, "route": route_result}

    # ---- 路由 ----
    try:
        route_result = await asyncio.to_thread(
            route,
            text,
            history,
            session.get("last_code"),
            session.get("last_period"),
        )
    except Exception as exc:
        log.exception("路由失败")
        route_result = RouteResult(agent_key="fallback", confidence=0.0)
        message = await asyncio.to_thread(
            _persist,
            session_id,
            user_id,
            channel,
            content=TIMEOUT_TEXT,
            agent="fallback",
            intent="error",
            confidence=route_result.confidence,
            entities=_entities(route_result),
            tool_calls=None,
            tokens_in=None,
            tokens_out=None,
            latency_ms=elapsed_ms(),
            status="error",
            error=f"{type(exc).__name__}: {exc}",
        )
        await _emit_final(on_delta, TIMEOUT_TEXT)
        await asyncio.to_thread(_touch, session_id, route_result)
        return {"message": message, "route": route_result}

    # ---- clarify：不跑 agent ----
    if route_result.clarify:
        message = await asyncio.to_thread(
            _persist,
            session_id,
            user_id,
            channel,
            content=route_result.clarify,
            agent="fallback",
            intent="clarify",
            confidence=route_result.confidence,
            entities=_entities(route_result),
            tool_calls=None,
            tokens_in=None,
            tokens_out=None,
            latency_ms=elapsed_ms(),
            status="ok",
            error=None,
        )
        await _emit_final(on_delta, route_result.clarify)
        await asyncio.to_thread(_touch, session_id, route_result)
        return {"message": message, "route": route_result}

    # ---- 目标 agent 是否启用 ----
    try:
        agents = await asyncio.to_thread(effective_agents)
    except Exception as exc:
        log.exception("读取 agent 注册表失败")
        message = await asyncio.to_thread(
            _persist,
            session_id,
            user_id,
            channel,
            content=TIMEOUT_TEXT,
            agent=route_result.agent_key,
            intent="error",
            confidence=route_result.confidence,
            entities=_entities(route_result),
            tool_calls=None,
            tokens_in=None,
            tokens_out=None,
            latency_ms=elapsed_ms(),
            status="error",
            error=f"{type(exc).__name__}: {exc}",
        )
        await _emit_final(on_delta, TIMEOUT_TEXT)
        await asyncio.to_thread(_touch, session_id, route_result)
        return {"message": message, "route": route_result}

    if route_result.agent_key not in agents:
        message = await asyncio.to_thread(
            _persist,
            session_id,
            user_id,
            channel,
            content=_DISABLED_TEXT,
            agent=route_result.agent_key,
            intent="disabled",
            confidence=route_result.confidence,
            entities=_entities(route_result),
            tool_calls=None,
            tokens_in=None,
            tokens_out=None,
            latency_ms=elapsed_ms(),
            status="ok",
            error=None,
        )
        await _emit_final(on_delta, _DISABLED_TEXT)
        await asyncio.to_thread(_touch, session_id, route_result)
        return {"message": message, "route": route_result}

    spec = agents[route_result.agent_key]
    today = time.strftime("%Y-%m-%d")
    messages = await asyncio.to_thread(
        lambda: context.build_messages(
            session, history, text, spec, today, role, include_skills=True
        )
    )
    active_skill_names = [
        s.name for s in skill_loader.match_skills(text, agent_key=spec.key)
    ]
    if active_skill_names:
        log.info("自动激活 SKILL: agent=%s skills=%s", spec.key, active_skill_names)
    timeout = await asyncio.to_thread(_llm_timeout, user, role)

    # ---- 线程增量 → 事件循环队列 → 异步 on_delta（有序无损） ----
    loop = asyncio.get_running_loop()
    queue: "asyncio.Queue" = asyncio.Queue()
    # 等待超时后线程可能仍在跑：关闭增量入口，避免队列继续增长
    state = {"closed": False}

    def emit(delta: str) -> None:
        """worker 线程回调：只把增量排进事件循环，不直接触碰 asyncio 对象。"""
        if state["closed"]:
            return
        try:
            loop.call_soon_threadsafe(queue.put_nowait, delta)
        except RuntimeError:
            log.warning("事件循环已关闭，丢弃增量: %r", delta)

    consumer = asyncio.create_task(_drain(queue, on_delta))

    try:
        async with _SEMAPHORE:
            # run_agent 内部已按 deadline 兜底工具/流；这里再加一层硬上限，
            # 保证等待线程本身有界，取消时尽快释放 LLM 并发许可。
            run_result = await asyncio.wait_for(
                asyncio.to_thread(
                    lambda: run_agent(
                        spec,
                        messages,
                        role,
                        emit,
                        timeout,
                        user_id=user_id,
                        enable_skills=True,
                        channel=channel,
                        wecom_userid=user.get("wecom_userid"),
                        session_id=session_id,
                        is_super_admin=is_super_admin,
                        current_text=text,
                    )
                ),
                timeout=timeout + 5,
            )
    except asyncio.TimeoutError:
        log.error("agent 线程等待超时: %s", route_result.agent_key)
        run_result = AgentRunResult(
            content=TIMEOUT_TEXT,
            tool_calls=[],
            tokens_in=0,
            tokens_out=0,
            status="timeout",
            error="agent 线程整体超时",
        )
    except Exception as exc:  # run_agent 自身已兜底，这里防极端线程错误
        log.exception("agent 线程异常")
        run_result = AgentRunResult(
            content=TIMEOUT_TEXT,
            tool_calls=[],
            tokens_in=0,
            tokens_out=0,
            status="error",
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        state["closed"] = True
        try:
            loop.call_soon_threadsafe(queue.put_nowait, _SENTINEL)
        except RuntimeError:
            pass
        try:
            await consumer
        except Exception:
            log.exception("增量消费任务异常")

    # 本次回答产生了新提案但模型没写确认提示时，补一行固定提示（确定性）。
    proposal_created = any(
        isinstance(tc, dict)
        and tc.get("name") in ("propose_code_change", "request_git_push")
        and tc.get("ok")
        for tc in (run_result.tool_calls or [])
    )
    if proposal_created and user_id is not None:
        try:
            active = await asyncio.to_thread(
                lambda: job_store.list_active_proposals(
                    user_id=int(user_id),
                    channel=channel,
                    session_id=session_id,
                    ttl_minutes=dev_flow.proposal_ttl_minutes(),
                )
            )
        except Exception:
            log.exception("读取刚创建的提案失败 session=%s", session_id)
            active = []
        if active:
            pid = str(active[0].get("id") or "")
            content_now = run_result.content or ""
            if pid and (str(pid) not in content_now or "确认修改" not in content_now):
                footer = f"\n\n请回复「确认修改 {pid}」或「取消 {pid}」。"
                run_result.content = content_now + footer
                await _emit_final(on_delta, footer)

    message = await asyncio.to_thread(
        _persist,
        session_id,
        user_id,
        channel,
        content=run_result.content,
        agent=route_result.agent_key,
        intent=route_result.agent_key,
        confidence=route_result.confidence,
        entities=_entities(route_result),
        tool_calls=run_result.tool_calls,
        tokens_in=run_result.tokens_in,
        tokens_out=run_result.tokens_out,
        latency_ms=elapsed_ms(),
        status=run_result.status,
        error=run_result.error,
    )
    await asyncio.to_thread(_touch, session_id, route_result)
    return {"message": message, "route": route_result}
