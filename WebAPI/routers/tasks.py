# -*- coding: utf-8 -*-
"""任务运行接口（design D13 / Task 11）。

- ``GET  /api/tasks``：运行台账（kind/status/limit 过滤），登录即可读；
- ``GET  /api/tasks/stream``：SSE（``event: task``），连接先推最近 50 条，
  之后推送订阅更新，每 15 秒一个心跳注释；断开即退订；
- ``POST /api/tasks/{run_id}/cancel``：取消排队任务，需 ``manage`` 或管理员。

取消经 ``task_manager.cancel``：store 取消成功后向订阅者推送最新 run。
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from ..auth import get_current_user
from ..config import PG_DSN
from ..tasks import task_manager, task_store
from ..tasks import watchdog as watchdog_mod

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

log = logging.getLogger("tasks.router")

_NO_PG = "数据库未配置"

# 连接时先推送的最近运行条数。
TASK_STREAM_INITIAL = 50
# SSE 心跳间隔（秒）：代理空闲超时通常 ≥ 30s。
HEARTBEAT_SECONDS = 15


def _task_sse(run: dict) -> str:
    """``event: task`` 帧（data 为单行 run 字典 JSON）。"""
    return f"event: task\ndata: {json.dumps(run, ensure_ascii=False)}\n\n"


async def _stream_tasks(queue: asyncio.Queue):
    """订阅队列 → SSE 帧；生成器关闭时退订（客户端断开由 Starlette 触发）。"""
    try:
        try:
            runs = await asyncio.to_thread(
                task_store.list_runs, "", "", TASK_STREAM_INITIAL
            )
        except Exception:
            log.exception("读取最近任务失败，SSE 仅推送后续变更")
            runs = []
        for run in runs or []:
            yield _task_sse(run)

        while True:
            try:
                run = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
            except TimeoutError:
                yield ": ping\n\n"
                continue
            yield _task_sse(run)
    finally:
        task_manager.unsubscribe(queue)


@router.get("")
async def list_tasks(
    kind: str = "",
    status: str = "",
    limit: int = 50,
    user: dict = Depends(get_current_user),
):
    """任务运行台账（任何已登录用户可读）。"""
    return await asyncio.to_thread(
        task_store.list_runs, kind, status, max(1, min(int(limit), 500))
    )


@router.get("/stream")
async def stream_tasks(user: dict = Depends(get_current_user)):
    """任务状态 SSE 流。"""
    queue = task_manager.subscribe()
    return StreamingResponse(
        _stream_tasks(queue),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _require_pg() -> None:
    if not PG_DSN:
        raise HTTPException(status_code=503, detail=_NO_PG)


async def _ensure_reachable() -> None:
    """PG 已配置但不可达时返回 503（不能伪装成「取消失败」）。"""
    _require_pg()
    if not await asyncio.to_thread(task_store.is_available):
        raise HTTPException(status_code=503, detail=_NO_PG)


@router.get("/watchdog")
async def watchdog_status(user: dict = Depends(get_current_user)):
    """后台任务守护进程状态（受管循环存活、巡检与补跑状态）。"""
    return watchdog_mod.watchdog.get_status()


@router.post("/watchdog/patrol")
async def trigger_watchdog_patrol(user: dict = Depends(get_current_user)):
    """手动触发一次守护进程即时巡检；需 ``manage`` 权限或管理员。"""
    if not (user.get("is_admin") or "manage" in (user.get("perms") or [])):
        raise HTTPException(status_code=403, detail="无管理权限")
    return watchdog_mod.watchdog.trigger_patrol()


@router.post("/{run_id}/cancel")
async def cancel_task(run_id: int, user: dict = Depends(get_current_user)):
    """取消排队中的任务；需 ``manage`` 权限或管理员。"""
    if not (user.get("is_admin") or "manage" in (user.get("perms") or [])):
        raise HTTPException(status_code=403, detail="无管理权限")
    await _ensure_reachable()
    success = await task_manager.cancel(run_id)
    return {"success": bool(success)}
