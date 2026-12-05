# -*- coding: utf-8 -*-
"""通知路由管理接口（design D4 / Task 11，权限 ``notify:manage``）。

- ``GET  /api/notify/routes``                    路由表（无 PG → 空）
- ``PUT  /api/notify/routes/{event_type}``       新建/覆盖路由；未知事件或渠道 → 422
- ``GET  /api/notify/channels``                  渠道配置状态 ``[{name, configured}]``
- ``POST /api/notify/channels/{channel}/test``   向该渠道发测试消息（不写投递日志）
- ``GET  /api/notify/deliveries``                投递日志（channel/status/limit 过滤）

无 PG：路由与投递日志返回空；写路由返回 503 ``{"detail": "数据库未配置"}``
（以 ``upsert_route`` 回显 ``created_at is None`` 判定未落库）。
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException

from ..auth import require_perm
from ..notify import CHANNELS, EVENT_TYPES, route_store

router = APIRouter(prefix="/api/notify", tags=["notify"])

_MANAGE = require_perm("notify:manage")

TEST_TITLE = "测试消息"
TEST_BODY = "这是一条来自 chan.py 的渠道测试消息，收到即代表渠道配置正常。"
# 按用户投递的渠道需要 target=用户 id；其余渠道读全局配置，target 为空。
_PER_USER_CHANNELS = ("in_app", "wecom_bot")
_NO_PG = "数据库未配置"


@router.get("/routes")
async def list_routes(user: dict = Depends(_MANAGE)):
    """全部事件类型的通知路由。"""
    return await asyncio.to_thread(route_store.list_routes)


@router.put("/routes/{event_type}")
async def upsert_route(event_type: str, body: dict, user: dict = Depends(_MANAGE)):
    """新建或覆盖一条路由（``{channels, min_role, enabled}``）。"""
    if event_type not in EVENT_TYPES:
        raise HTTPException(status_code=422, detail=f"未知事件类型：{event_type}")

    channels = body.get("channels")
    if not isinstance(channels, list):
        raise HTTPException(status_code=422, detail="channels 必须是数组")
    unknown = [str(name) for name in channels if name not in CHANNELS]
    if unknown:
        raise HTTPException(
            status_code=422, detail=f"未知渠道：{', '.join(unknown)}"
        )

    min_role = str(body.get("min_role") or "viewer")
    enabled = bool(body.get("enabled", True))
    try:
        result = await asyncio.to_thread(
            route_store.upsert_route,
            event_type,
            [str(name) for name in channels],
            min_role,
            enabled,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    if result.get("created_at") is None:
        raise HTTPException(status_code=503, detail=_NO_PG)
    return result


@router.get("/channels")
async def list_channels(user: dict = Depends(_MANAGE)):
    """渠道名与配置状态（只看环境变量/运行时实例，不发网络请求）。"""
    return [
        {"name": name, "configured": bool(channel.is_configured())}
        for name, channel in CHANNELS.items()
    ]


@router.post("/channels/{channel}/test")
async def test_channel(channel: str, user: dict = Depends(_MANAGE)):
    """向指定渠道发一条测试消息；返回投递结果，**不写** notify_delivery。"""
    target = CHANNELS.get(channel)
    if target is None:
        raise HTTPException(status_code=404, detail=f"未知渠道：{channel}")

    send_to = str(user.get("id")) if channel in _PER_USER_CHANNELS else ""
    result = await asyncio.to_thread(
        target.send, send_to, TEST_TITLE, TEST_BODY, "markdown"
    )
    return {
        "ok": bool(getattr(result, "ok", False)),
        "error": getattr(result, "error", None),
        "latency_ms": int(getattr(result, "latency_ms", 0) or 0),
    }


@router.get("/deliveries")
async def list_deliveries(
    channel: str = "",
    status: str = "",
    limit: int = 100,
    user: dict = Depends(_MANAGE),
):
    """投递日志（channel/status 过滤，最新在前）。"""
    return await asyncio.to_thread(
        route_store.list_deliveries,
        channel=channel,
        status=status,
        limit=limit,
    )
