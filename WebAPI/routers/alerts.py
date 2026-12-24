# -*- coding: utf-8 -*-
"""预警中心路由（design §7 / Task 11）。

权限：读 ``menu:alerts``；写 ``alert:manage``。归属：非管理员只能看到/修改
自己的规则，他人规则一律 404（不泄漏存在性）；管理员可见全部。``PUT`` 的
``owner_user_id`` 被剥离，规则不能通过更新转移归属。

创建/更新校验（422）：``rule_type`` 不在 ``RULE_TYPES``、``params`` 缺必填键、
行情类规则 ``code`` 与 ``codes`` 同时为空。

无 PG 时：读返回空集合；写返回 503 ``{"detail": "数据库未配置"}``。
所有 store 调用经 ``asyncio.to_thread`` 避免阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import math

from fastapi import APIRouter, Depends, HTTPException

from ..alerts import RULE_TYPES, alert_engine, alert_store
from ..alerts.indicators import QUOTE_RULES
from ..auth import require_perm
from ..config import PG_DSN

router = APIRouter(prefix="/api/alerts", tags=["alerts"])

_READ = require_perm("menu:alerts")
_WRITE = require_perm("alert:manage")

# 规则类型 → params 必填键（与 indicators 的读取键一致）。
_REQUIRED_PARAMS: dict[str, tuple[str, ...]] = {
    "price_above": ("threshold",),
    "price_below": ("threshold",),
    "price_cross_below": ("threshold",),
    "price_cross_above": ("threshold",),
    "pct_change": ("threshold",),
    "volume_ratio": ("threshold",),
    "ma_cross": ("fast", "slow"),
    "macd_cross": (),
    "rsi_threshold": ("threshold",),
    "bsp_new": (),
    "pattern_new": (),
    "strategy_new": (),
    "monitor_pnl": ("threshold",),
}

# PUT 允许修改的字段；owner_user_id 刻意不在其中（不可转移归属）。
_PATCHABLE = (
    "name",
    "market",
    "code",
    "codes",
    "kl_type",
    "rule_type",
    "params",
    "enabled",
    "cooldown_minutes",
    "max_triggers_per_day",
    "notify_level",
)
_VALIDATED_KEYS = ("rule_type", "params", "code", "codes")

_NO_PG = "数据库未配置"


def _require_pg() -> None:
    if not PG_DSN:
        raise HTTPException(status_code=503, detail=_NO_PG)


def _validate_rule(data: dict) -> None:
    """规则类型、必填参数与行情类代码校验（任一不满足 → 422）。"""
    rule_type = str(data.get("rule_type") or "")
    if rule_type not in RULE_TYPES:
        raise HTTPException(
            status_code=422, detail=f"未知规则类型：{rule_type or '（空）'}"
        )

    params = data.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise HTTPException(status_code=422, detail="params 必须是对象")
    for key in _REQUIRED_PARAMS[rule_type]:
        value = params.get(key)
        if value is None or value == "":
            raise HTTPException(
                status_code=422, detail=f"params 缺少必填键：{key}"
            )

    if rule_type in ("price_cross_below", "price_cross_above"):
        try:
            threshold = float(params.get("threshold"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="阈值必须为正数") from None
        if not math.isfinite(threshold) or threshold <= 0:
            raise HTTPException(status_code=422, detail="阈值必须为正数")

    if rule_type in QUOTE_RULES:
        codes = data.get("codes")
        codes = (
            [str(c) for c in codes if str(c or "").strip()]
            if isinstance(codes, list)
            else []
        )
        if not str(data.get("code") or "").strip() and not codes:
            raise HTTPException(
                status_code=422, detail="行情类规则需要 code 或 codes"
            )


def _patch_and_validate(existing: dict, body: dict) -> dict:
    """剥离不可改字段，并按合并后的最终状态校验。"""
    patch = {key: body[key] for key in _PATCHABLE if key in body}
    merged = {key: existing.get(key) for key in _VALIDATED_KEYS}
    merged.update({key: patch[key] for key in _VALIDATED_KEYS if key in patch})
    _validate_rule(merged)
    return patch


async def _rule_missing(write: bool) -> HTTPException:
    """规则未命中：写路径先区分「PG 不可达」（503）与「确实不存在」（404）。"""
    if write and not await asyncio.to_thread(alert_store.is_available):
        return HTTPException(status_code=503, detail=_NO_PG)
    return HTTPException(status_code=404, detail="规则不存在")


async def _visible_rule(rule_id: int, user: dict, *, write: bool = False) -> dict:
    """读取当前用户可见的规则；不存在或他人规则统一 404（写路径见 ``_rule_missing``）。"""
    rule = await asyncio.to_thread(alert_store.get_rule, rule_id)
    if rule is None:
        raise await _rule_missing(write)
    if not user.get("is_admin") and rule.get("owner_user_id") != user.get("id"):
        raise HTTPException(status_code=404, detail="规则不存在")
    return rule


# ---- 规则 ----


@router.get("/rules")
async def list_rules(user: dict = Depends(_READ)):
    """规则列表：非管理员只返回自己的规则。"""
    return await asyncio.to_thread(
        alert_store.list_rules,
        owner_user_id=user.get("id"),
        is_admin=bool(user.get("is_admin")),
    )


@router.post("/rules")
async def create_rule(body: dict, user: dict = Depends(_WRITE)):
    """新建规则；归属强制为当前用户（忽略 body 中的 owner_user_id）。"""
    data = dict(body or {})
    data["owner_user_id"] = user.get("id")
    _validate_rule(data)
    _require_pg()
    rule = await asyncio.to_thread(alert_store.create_rule, data)
    if not rule:
        raise HTTPException(status_code=503, detail=_NO_PG)
    return rule


@router.put("/rules/{rule_id}")
async def update_rule(rule_id: int, body: dict, user: dict = Depends(_WRITE)):
    """更新规则（仅本人，管理员不限）；归属字段不可修改。"""
    _require_pg()
    existing = await _visible_rule(rule_id, user, write=True)
    patch = _patch_and_validate(existing, body or {})
    rule = await asyncio.to_thread(alert_store.update_rule, rule_id, patch)
    if rule is None:
        raise HTTPException(status_code=503, detail=_NO_PG)
    return rule


@router.delete("/rules/{rule_id}")
async def delete_rule(rule_id: int, user: dict = Depends(_WRITE)):
    """删除规则（仅本人，管理员不限）。"""
    _require_pg()
    await _visible_rule(rule_id, user, write=True)
    deleted = await asyncio.to_thread(alert_store.delete_rule, rule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="规则不存在")
    return {"success": True}


async def _set_enabled(rule_id: int, enabled: bool, user: dict) -> dict:
    _require_pg()
    await _visible_rule(rule_id, user, write=True)
    rule = await asyncio.to_thread(
        alert_store.update_rule, rule_id, {"enabled": enabled}
    )
    if rule is None:
        raise HTTPException(status_code=503, detail=_NO_PG)
    return rule


@router.post("/rules/{rule_id}/enable")
async def enable_rule(rule_id: int, user: dict = Depends(_WRITE)):
    """启用规则。"""
    return await _set_enabled(rule_id, True, user)


@router.post("/rules/{rule_id}/disable")
async def disable_rule(rule_id: int, user: dict = Depends(_WRITE)):
    """停用规则。"""
    return await _set_enabled(rule_id, False, user)


@router.post("/rules/{rule_id}/test")
async def test_rule(rule_id: int, user: dict = Depends(_WRITE)):
    """用实时行情试算一次；不写触发记录、不发通知。"""
    _require_pg()
    if not await asyncio.to_thread(alert_store.is_available):
        raise HTTPException(status_code=503, detail=_NO_PG)
    await _visible_rule(rule_id, user)
    return await asyncio.to_thread(alert_engine.test_rule, rule_id)


@router.get("/rules/{rule_id}/triggers")
async def list_triggers(
    rule_id: int, limit: int = 50, user: dict = Depends(_READ)
):
    """规则的触发明细（最新在前）。"""
    await _visible_rule(rule_id, user)
    return await asyncio.to_thread(alert_store.list_triggers, rule_id, limit)


# ---- 站内通知（只读本人） ----


@router.get("/notifications")
async def list_notifications(
    unread_only: bool = False, limit: int = 100, user: dict = Depends(_READ)
):
    """当前用户的站内通知。"""
    return await asyncio.to_thread(
        alert_store.list_notifications,
        user.get("id"),
        unread_only=unread_only,
        limit=limit,
    )


async def _ensure_reachable() -> None:
    """PG 已配置但不可达时返回 503（写接口不能伪装成 success=false）。"""
    _require_pg()
    if not await asyncio.to_thread(alert_store.is_available):
        raise HTTPException(status_code=503, detail=_NO_PG)


@router.post("/notifications/read-all")
async def mark_all_read(user: dict = Depends(_READ)):
    """全部标为已读。"""
    await _ensure_reachable()
    updated = await asyncio.to_thread(alert_store.mark_all_read, user.get("id"))
    return {"success": True, "updated": int(updated or 0)}


@router.post("/notifications/{notif_id}/read")
async def mark_read(notif_id: int, user: dict = Depends(_READ)):
    """标记单条已读（不属于本人或已读 → success=false）。"""
    await _ensure_reachable()
    changed = await asyncio.to_thread(
        alert_store.mark_read, notif_id, user.get("id")
    )
    return {"success": bool(changed)}
