# -*- coding: utf-8 -*-
"""
内部 agent 接口 — `POST /api/agent/ask`（design §11.1）。

与企微通道共用 `agents.pipeline.run`：本路由只负责 Web 侧的会话解析、用户
消息落库与 SSE 转发，路由/工具循环/assistant 落库都在 pipeline 内完成。

事件契约（data: 单行 JSON，与 qa.py 一致）：
- {"type":"delta","text":"..."}                          LLM 增量文本
- {"type":"done","message_id":..,"agent":..,"session_id":..}  完成（assistant 已落库）
- {"type":"error","detail":"..."}                        管线异常

会话归属：请求携带的 session_id 仅在属于当前用户时采用；否则回退到本人的
`web` open 会话，仍没有则新建。用户消息在调用管线前先落库（因此客户端中断
也不会丢提问）；客户端断开后停止向该连接发送增量。
"""

import asyncio
import json
import logging
import threading
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from ..agents import pipeline
from ..auth import get_current_user
from ..wecom import session_store

log = logging.getLogger("agent.api")

router = APIRouter(prefix="/api/agent", tags=["agent"])

CHANNEL = "web"


class AskBody(BaseModel):
    """Web 问答请求体（code/period 显式给出时作为本会话的上下文种子）。"""

    text: str
    code: Optional[str] = None
    period: Optional[str] = None
    session_id: Optional[int] = None


def _sse(obj: dict) -> str:
    """SSE 事件：data: 携带的单行 JSON（ensure_ascii=False）。"""
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


async def _resolve_session(user_id: int, session_id: Optional[int]) -> dict:
    """解析本次问答使用的会话。

    - 给定 session_id 且属于当前用户 → 采用；
    - 否则取本人 web 渠道最近的 open 会话；
    - 仍没有 → 新建。
    """
    if session_id is not None:
        candidate = await asyncio.to_thread(session_store.get_session, session_id)
        if candidate is not None and candidate.get("user_id") == user_id:
            return candidate
    session = await asyncio.to_thread(
        session_store.get_open_session, user_id, CHANNEL
    )
    if session is None:
        session = await asyncio.to_thread(
            session_store.create_session, user_id, CHANNEL
        )
    return session


@router.post("/ask")
async def agent_ask(
    body: AskBody,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    """Web 端流式问答（SSE delta/done/error），复用企微问答管线。"""
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="text is required")

    user_id = current_user.get("id")
    if user_id is None:
        raise HTTPException(status_code=401, detail="未提供认证信息")

    session = await _resolve_session(int(user_id), body.session_id)

    # 显式 code/period 先写入会话上下文，路由与后续轮次都能继承
    if body.code or body.period:
        await asyncio.to_thread(
            session_store.touch_session, session["id"], body.code, body.period
        )
        if body.code:
            session["last_code"] = body.code
        if body.period:
            session["last_period"] = body.period

    # 先落用户消息（无企微 msg_id，唯一索引去重在此路径不可能命中）
    await asyncio.to_thread(
        session_store.append_user_message,
        session["id"],
        int(user_id),
        CHANNEL,
        text,
        "text",
        None,
        None,
    )

    # 客户端断开监听（照抄 qa.py：响应任务取消后仍要通知生成器停止发送）
    aborted = threading.Event()
    loop = asyncio.get_running_loop()

    async def _watch_disconnect() -> None:
        while True:
            message = await request.receive()
            if message.get("type") == "http.disconnect":
                aborted.set()
                return

    watcher = asyncio.create_task(_watch_disconnect())

    async def event_stream():
        queue: "asyncio.Queue" = asyncio.Queue()

        async def on_delta(delta: str) -> None:
            await queue.put(("delta", delta))

        async def runner() -> None:
            try:
                result = await pipeline.run(
                    current_user, session, text, on_delta=on_delta
                )
                await queue.put(("done", result))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Web 问答管线异常: user_id=%s", user_id)
                await queue.put(("error", str(exc) or exc.__class__.__name__))

        consumer = asyncio.create_task(runner())
        try:
            while True:
                kind, payload = await queue.get()
                if kind == "delta":
                    if aborted.is_set():
                        break
                    yield _sse({"type": "delta", "text": payload})
                elif kind == "error":
                    yield _sse({"type": "error", "detail": payload})
                    break
                else:
                    if aborted.is_set():
                        break
                    message = (payload or {}).get("message") or {}
                    yield _sse(
                        {
                            "type": "done",
                            "message_id": message.get("id"),
                            "agent": message.get("agent"),
                            "session_id": session["id"],
                        }
                    )
                    break
        finally:
            if not consumer.done():
                consumer.cancel()
                try:
                    await consumer
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("问答消费任务退出异常")
            try:
                loop.call_soon_threadsafe(watcher.cancel)
            except RuntimeError:
                pass  # 事件循环已关闭

    return StreamingResponse(event_stream(), media_type="text/event-stream")
