# -*- coding: utf-8 -*-
"""信号中心路由（design D2 / Task 11，权限 ``menu:signals``）。

- ``GET /api/signals``：分页台账，每项附带 ``outcomes``（T+1/3/5/10 评估结果）；
- ``GET /api/signals/stats``：按维度统计（透传 store）；
- ``GET /api/signals/{event_id}``：单事件 + 结果；不存在 → 404；
- ``POST /api/signals/{event_id}/close``：关闭信号；不存在 → 404。

时间戳统一为毫秒整数（由 store 转换）；无 PG 时读接口返回空集合，写接口
返回 503 ``{"detail": "数据库未配置"}``。所有 store 调用经 ``asyncio.to_thread``
避免阻塞事件循环。
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth import require_perm
from ..config import PG_DSN
from ..news import news_store
from ..news.context import normalize_code
from ..signals import signal_store

router = APIRouter(prefix="/api/signals", tags=["signals"])

_READ = require_perm("menu:signals")


# 单页上限：每项结果一次批量查询，过大页会拖垮事件循环/数据库。
MAX_PAGE_SIZE = 200


def _require_pg() -> None:
    """写接口前置检查：未配置 PG_DSN 时 503（与其它 store 同口径）。"""
    if not PG_DSN:
        raise HTTPException(status_code=503, detail="数据库未配置")


async def _with_outcomes(events: list[dict]) -> list[dict]:
    """给整页事件补 ``outcomes``：一次批量查询（一条连接）。"""
    if not events:
        return []
    grouped = await asyncio.to_thread(
        signal_store.list_outcomes_many,
        [event["id"] for event in events],
    )
    return [
        {**event, "outcomes": list(grouped.get(event["id"]) or [])}
        for event in events
    ]


def _news_for_event(event: dict) -> list[dict]:
    """事件代码最近的新闻（最多 5 条）；代码非法/存储失败返回空列表。"""
    code = normalize_code(event.get("code") or "")
    if not code:
        return []
    try:
        grouped = news_store.latest_for_codes([code], 5)
    except Exception:
        return []
    if not isinstance(grouped, dict):
        return []
    return list(grouped.get(code) or [])[:5]


@router.get("")
async def list_signals(
    kind: str = "",
    type_: str = Query("", alias="type"),
    code: str = "",
    kl_type: str = "",
    status: str = "",
    date_from: str = "",
    date_to: str = "",
    min_score: float | None = None,
    page: int = 1,
    page_size: int = 20,
    user: dict = Depends(_READ),
):
    """信号台账分页查询：``{items, total, page, page_size}``，每项附 outcomes。"""
    page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
    result = await asyncio.to_thread(
        signal_store.list_events,
        kind=kind,
        type_=type_,
        code=code,
        kl_type=kl_type,
        status=status,
        date_from=date_from,
        date_to=date_to,
        min_score=min_score,
        page=page,
        page_size=page_size,
    )
    result["items"] = await _with_outcomes(result.get("items") or [])
    return result


@router.get("/stats")
async def signal_stats(
    group_by: str = "type",
    kind: str = "",
    date_from: str = "",
    date_to: str = "",
    user: dict = Depends(_READ),
):
    """按 ``group_by`` 统计已有 T+1 结果的信号（无 PG → 空列表）。"""
    return await asyncio.to_thread(
        signal_store.stats,
        group_by=group_by,
        kind=kind,
        date_from=date_from,
        date_to=date_to,
    )


@router.get("/{event_id}")
async def get_signal(event_id: int, user: dict = Depends(_READ)):
    """单条信号 + 全部周期结果；不存在 → 404。"""
    event = await asyncio.to_thread(signal_store.get_event, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="信号不存在")
    event["outcomes"] = await asyncio.to_thread(
        signal_store.list_outcomes, event_id
    )
    event["news"] = await asyncio.to_thread(_news_for_event, event)
    return event


@router.post("/{event_id}/close")
async def close_signal(event_id: int, user: dict = Depends(_READ)):
    """关闭信号；已关闭再关闭按成功处理（幂等），不存在 → 404。"""
    _require_pg()
    event = await asyncio.to_thread(signal_store.get_event, event_id)
    if event is None:
        # 区分「行不存在」与「PG 已配置但不可达」：后者必须是 503。
        if not await asyncio.to_thread(signal_store.is_available):
            raise HTTPException(status_code=503, detail="数据库未配置")
        raise HTTPException(status_code=404, detail="信号不存在")
    await asyncio.to_thread(signal_store.close_event, event_id)
    return {"success": True}
