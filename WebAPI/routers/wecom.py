# -*- coding: utf-8 -*-
"""
企微管理接口 — `/api/wecom/*`（design §11.2）。

权限：读接口挂 `require_menu_system`（menu:system），写接口挂 `require_manage`
（manage）；会话读取额外收紧：非管理员只能看自己的会话（他人 → 403）。

数据源：bot 实例由 `app.py::_lifespan` 存入 `app.state.wecom_bot`（禁用时为
None，本模块绝不自行构造第二个 bot）；其余均为 wecom/* store 的真实 PG 读写。
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..agents.registry import AGENTS, AgentSpec, effective_agents
from ..auth import require_manage, require_menu_system
from ..system_store import list_users
from ..wecom import (
    agent_store,
    identity,
    interaction_log,
    push_scheduler,
    push_store,
    session_store,
)
from ..wecom import settings as wecom_settings

log = logging.getLogger("wecom.api")

router = APIRouter(prefix="/api/wecom", tags=["wecom"])

# 推送时点必须严格匹配 HH:MM（00:00–23:59）
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# 会话列表 / 日志条数上限
_SESSION_LIMIT_MAX = 500
_LOG_LIMIT_MAX = 1000


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------

class AgentUpdate(BaseModel):
    name: Optional[str] = None
    system_prompt: Optional[str] = None
    enabled: Optional[bool] = None


class PushTaskBody(BaseModel):
    key: str = Field(min_length=1)
    name: str = Field(min_length=1)
    time: str = Field(min_length=1)
    trading_day_only: bool = True
    params: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class IdentityBindBody(BaseModel):
    wecom_userid: str = Field(min_length=1)
    user_id: int
    display_name: Optional[str] = None


class BlockedBody(BaseModel):
    blocked: bool


class EodBspDigestBody(BaseModel):
    target_date: Optional[str] = None
    force: bool = False
    dry_run: bool = False
    ensure_bsp: bool = False


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _bot(request: Request):
    """取 lifespan 注入的 bot 实例（未启用/未配置时为 None）。"""
    return getattr(request.app.state, "wecom_bot", None)


def _validate_hhmm(value: str) -> str:
    if not _HHMM_RE.match(str(value or "")):
        raise HTTPException(status_code=422, detail="time 需为 HH:MM（00:00–23:59）")
    return value


async def _reload_scheduler() -> None:
    """后台变更后重载推送调度；reload 失败只记日志，绝不让管理请求失败。"""
    try:
        await push_scheduler.reload()
    except Exception:
        log.exception("推送调度 reload 失败（已忽略，管理接口照常返回）")


def _is_unique_violation(exc: Exception) -> bool:
    """psycopg2 唯一约束冲突（SQLSTATE 23505）；不引入顶层 psycopg2 依赖。"""
    return getattr(exc, "pgcode", None) == "23505" or type(exc).__name__ == "UniqueViolation"


def _agent_item(key: str, spec: AgentSpec, override: dict, enabled: bool) -> dict:
    """GET/PUT /agents 的统一行结构（system_prompt 空 = 沿用注册表默认）。"""
    return {
        "key": key,
        "name": (override or {}).get("name") or spec.name,
        "system_prompt": (override or {}).get("system_prompt") or "",
        "default_prompt": spec.default_prompt,
        "enabled": enabled,
        "tools": list(spec.tools),
        "min_role": spec.min_role,
    }


def _read_interaction_logs(
    user_id: Optional[int], date: str, level: str, limit: int
) -> list[dict]:
    """按行解析 interaction.log 并过滤；坏行/非对象行直接跳过。

    返回最近 limit 条（文件追加序的末尾），倒序输出（最新在前）。
    """
    path = os.path.join(interaction_log._log_dir(), interaction_log.LOG_FILENAME)
    if not os.path.exists(path):
        return []

    items: list[dict] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            if user_id is not None and record.get("user_id") != user_id:
                continue
            if date and not str(record.get("ts") or "").startswith(date):
                continue
            if level:
                # 历史/第三方行可能没有 level 字段：按 info 处理；大小写不敏感
                record_level = str(record.get("level") or "info").strip().lower()
                if record_level != level.strip().lower():
                    continue
            items.append(record)

    items = items[-limit:]
    items.reverse()
    return items


# ---------------------------------------------------------------------------
# 连接状态
# ---------------------------------------------------------------------------

@router.get("/status")
async def wecom_status(
    request: Request, current_user: dict = Depends(require_menu_system)
):
    """连接状态 + 推送任务摘要。bot 未启用时返回 {"state":"disabled"}。"""
    bot = _bot(request)
    bot_status = bot.get_status() if bot is not None else {"state": "disabled"}
    tasks = await asyncio.to_thread(push_store.list_tasks)
    last = [
        {
            "key": task.get("key"),
            "last_run_at": task.get("last_run_at"),
            "last_status": task.get("last_status"),
        }
        for task in tasks
    ]
    return {
        "bot": bot_status,
        "push": {"tasks": len(tasks), "last": last},
    }


@router.post("/reconnect")
async def wecom_reconnect(
    request: Request, current_user: dict = Depends(require_manage)
):
    """手动重连：停止当前长连接并重新启动（未配置 → 409）。"""
    bot = _bot(request)
    if bot is None:
        raise HTTPException(status_code=409, detail="bot not configured")
    await bot.stop()
    await bot.start()
    return bot.get_status()


# ---------------------------------------------------------------------------
# Agent 配置
# ---------------------------------------------------------------------------

@router.get("/agents")
async def wecom_agents(current_user: dict = Depends(require_menu_system)):
    """Agent 列表：注册表骨架 + DB 覆盖（禁用项也返回，便于后台重新启用）。"""
    effective = await asyncio.to_thread(effective_agents)
    overrides = await asyncio.to_thread(agent_store.load_agent_overrides)
    return [
        _agent_item(
            key,
            spec,
            overrides.get(key) or {},
            enabled=key in effective,
        )
        for key, spec in AGENTS.items()
    ]


@router.put("/agents/{key}")
async def wecom_update_agent(
    key: str,
    body: AgentUpdate,
    current_user: dict = Depends(require_manage),
):
    """修改 agent 的 name / system_prompt / enabled（局部更新）。

    `effective_agents()` 每次现取，因此无需重启服务；未知 key → 404。
    """
    spec = AGENTS.get(key)
    if spec is None:
        raise HTTPException(status_code=404, detail="agent not found: %s" % key)

    overrides = await asyncio.to_thread(agent_store.load_agent_overrides)
    override = overrides.get(key) or {}
    name = body.name if body.name is not None else (override.get("name") or spec.name)
    prompt = (
        body.system_prompt
        if body.system_prompt is not None
        else (override.get("system_prompt") or "")
    )
    enabled = (
        body.enabled
        if body.enabled is not None
        else bool(override.get("enabled", True))
    )

    await asyncio.to_thread(agent_store.upsert_agent, key, name, prompt, enabled)
    return _agent_item(key, spec, {"name": name, "system_prompt": prompt}, enabled)


# ---------------------------------------------------------------------------
# 推送任务
# ---------------------------------------------------------------------------

@router.get("/push-tasks")
async def wecom_push_tasks(current_user: dict = Depends(require_menu_system)):
    """全部推送任务（按时间点排序）。"""
    return await asyncio.to_thread(push_store.list_tasks)


@router.post("/push-tasks")
async def wecom_create_push_task(
    body: PushTaskBody, current_user: dict = Depends(require_manage)
):
    """新建推送任务；key 已存在 → 409（不再静默覆盖），随后重载调度。"""
    _validate_hhmm(body.time)
    existing = await asyncio.to_thread(push_store.get_task_by_key, body.key)
    if existing is not None:
        raise HTTPException(
            status_code=409, detail="push task key already exists: %s" % body.key
        )
    try:
        task = await asyncio.to_thread(
            push_store.upsert_task,
            body.key,
            body.name,
            body.time,
            body.trading_day_only,
            "group_webhook",
            body.params,
            body.enabled,
        )
    except Exception as e:
        # 预检查与实际 INSERT 之间的并发兜底
        if _is_unique_violation(e):
            raise HTTPException(
                status_code=409, detail="push task key already exists: %s" % body.key
            ) from e
        raise
    await _reload_scheduler()
    return task


@router.put("/push-tasks/{task_id}")
async def wecom_update_push_task(
    task_id: int,
    body: PushTaskBody,
    current_user: dict = Depends(require_manage),
):
    """按 id 更新推送任务（保留原 target）；key 撞车 → 409，随后重载调度。"""
    _validate_hhmm(body.time)
    existing = await asyncio.to_thread(push_store.get_task, task_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="push task not found: %s" % task_id)
    try:
        task = await asyncio.to_thread(
            push_store.upsert_task,
            body.key,
            body.name,
            body.time,
            body.trading_day_only,
            existing.get("target") or "group_webhook",
            body.params,
            body.enabled,
            task_id,
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="push task not found: %s" % task_id)
    except Exception as e:
        if _is_unique_violation(e):
            raise HTTPException(
                status_code=409, detail="push task key already exists: %s" % body.key
            ) from e
        raise
    await _reload_scheduler()
    return task


@router.delete("/push-tasks/{task_id}")
async def wecom_delete_push_task(
    task_id: int, current_user: dict = Depends(require_manage)
):
    """删除任务及其日志，随后重载调度。"""
    deleted = await asyncio.to_thread(push_store.delete_task, task_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="push task not found: %s" % task_id)
    await _reload_scheduler()
    return {"success": True}


@router.post("/push-tasks/{task_id}/run")
async def wecom_run_push_task(
    task_id: int, current_user: dict = Depends(require_manage)
):
    """手动立即执行一次（detail 标 manual）；执行体不抛出。"""
    task = await asyncio.to_thread(push_store.get_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="push task not found: %s" % task_id)
    result = await asyncio.to_thread(push_scheduler.execute_task, task, None, "manual")
    return result


@router.get("/push-tasks/{task_id}/logs")
async def wecom_push_task_logs(
    task_id: int,
    limit: int = Query(10),
    current_user: dict = Depends(require_menu_system),
):
    """某任务最近推送日志（默认 10 条）。"""
    task = await asyncio.to_thread(push_store.get_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="push task not found: %s" % task_id)
    capped = min(max(int(limit), 1), 200)
    return await asyncio.to_thread(push_store.list_logs, task_id, capped)


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------

@router.get("/sessions")
async def wecom_sessions(
    user_id: Optional[int] = Query(None),
    limit: int = Query(100),
    current_user: dict = Depends(require_menu_system),
):
    """会话列表；管理员可看全部，非管理员强制只能看自己（他人 → 403）。"""
    is_admin = bool(current_user.get("is_admin"))
    if not is_admin:
        own_id = int(current_user.get("id"))
        if user_id is not None and int(user_id) != own_id:
            raise HTTPException(status_code=403, detail="无权查看他人会话")
        user_id = own_id
    capped = min(max(int(limit), 1), _SESSION_LIMIT_MAX)
    return await asyncio.to_thread(session_store.list_sessions, user_id, capped)


@router.get("/sessions/{session_id}/messages")
async def wecom_session_messages(
    session_id: int, current_user: dict = Depends(require_menu_system)
):
    """会话消息；不存在 → 404，非本人且非管理员 → 403。"""
    session = await asyncio.to_thread(session_store.get_session, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found: %s" % session_id)
    if not current_user.get("is_admin") and session.get("user_id") != current_user.get("id"):
        raise HTTPException(status_code=403, detail="无权查看他人会话")
    return await asyncio.to_thread(session_store.list_messages, session_id)


# ---------------------------------------------------------------------------
# 身份绑定
# ---------------------------------------------------------------------------

@router.get("/identities")
async def wecom_identities(current_user: dict = Depends(require_menu_system)):
    """企微身份绑定列表（含绑定用户的 username/nickname/role/enabled/blocked）。"""
    return await asyncio.to_thread(identity.list_identities)


@router.post("/identities")
async def wecom_bind_identity(
    body: IdentityBindBody, current_user: dict = Depends(require_manage)
):
    """预绑定/改绑企微 userid 到 app_user。

    若该 userid 之前绑在自动建档用户（wecom_ 前缀）上，先把会话与消息迁移到
    目标用户，再执行绑定（顺序不可反：绑定会删除旧绑定行/停用旧用户）。
    """
    users = await asyncio.to_thread(list_users)
    if not any(user.get("id") == body.user_id for user in users or []):
        raise HTTPException(status_code=404, detail="用户不存在: %s" % body.user_id)

    old = await asyncio.to_thread(
        identity.find_user_by_wecom_userid, body.wecom_userid
    )
    if (
        old is not None
        and old.get("id") != body.user_id
        and str(old.get("username") or "").startswith("wecom_")
    ):
        moved = await asyncio.to_thread(
            session_store.migrate_user, old["id"], body.user_id
        )
        log.info(
            "企微改绑迁移会话: wecom_userid=%s old=%s new=%s moved=%s",
            body.wecom_userid,
            old.get("id"),
            body.user_id,
            moved,
        )

    await asyncio.to_thread(
        identity.bind_identity,
        body.user_id,
        body.wecom_userid,
        body.display_name or "",
    )
    row = await asyncio.to_thread(
        identity.find_user_by_wecom_userid, body.wecom_userid
    )
    if row is None:  # 防御：绑定后必可查出
        raise HTTPException(status_code=500, detail="企微身份绑定失败")
    return row


@router.delete("/identities/{user_id}")
async def wecom_unbind_identity(
    user_id: int, current_user: dict = Depends(require_manage)
):
    """解除绑定（不删除 app_user）。"""
    hit = await asyncio.to_thread(identity.unbind_identity, user_id)
    if not hit:
        raise HTTPException(status_code=404, detail="identity not found: %s" % user_id)
    return {"success": True}


@router.post("/identities/{user_id}/blocked")
async def wecom_set_identity_blocked(
    user_id: int, body: BlockedBody, current_user: dict = Depends(require_manage)
):
    """封禁/解封企微身份（无绑定行时无副作用）。"""
    await asyncio.to_thread(identity.set_blocked, user_id, body.blocked)
    return {"success": True}


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------

@router.get("/settings")
async def wecom_get_settings(current_user: dict = Depends(require_menu_system)):
    """全部设置（内置 DEFAULTS 与 DB 覆盖合并）。"""
    return await asyncio.to_thread(wecom_settings.all_settings)


@router.put("/settings")
async def wecom_put_settings(
    payload: dict[str, Any] = Body(...),
    current_user: dict = Depends(require_manage),
):
    """批量写设置；键白名单（DEFAULTS + router_mode）与类型校验先于落库。"""
    allowed = set(wecom_settings.DEFAULTS) | {"router_mode"}
    unknown = [key for key in payload if key not in allowed]
    if unknown:
        raise HTTPException(
            status_code=422, detail="未知设置键: %s" % ", ".join(sorted(unknown))
        )

    for key, value in payload.items():
        if key == "router_mode" and value not in ("tools", "json"):
            raise HTTPException(
                status_code=422, detail="router_mode 只能是 tools 或 json"
            )
        if key.startswith("limit.") and not isinstance(value, dict):
            raise HTTPException(status_code=422, detail="%s 必须是对象" % key)

    for key, value in payload.items():
        await asyncio.to_thread(wecom_settings.set_setting, key, value)
    return await asyncio.to_thread(wecom_settings.all_settings)


# ---------------------------------------------------------------------------
# 交互日志
# ---------------------------------------------------------------------------

@router.get("/logs")
async def wecom_logs(
    user_id: Optional[int] = Query(None),
    date: str = Query(""),
    level: str = Query(""),
    limit: int = Query(200),
    current_user: dict = Depends(require_menu_system),
):
    """读取 interaction.log 并按 user_id / 日期前缀 / level 过滤，坏行跳过。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=422, detail="date 需为 YYYY-MM-DD")
    capped = min(max(int(limit), 1), _LOG_LIMIT_MAX)
    items = await asyncio.to_thread(
        _read_interaction_logs, user_id, date, level, capped
    )
    return {"items": items}


@router.post("/push/eod-bsp-digest")
async def wecom_push_eod_bsp_digest(
    body: EodBspDigestBody = Body(default_factory=EodBspDigestBody),
    current_user: dict = Depends(require_manage),
):
    """手动预览或推送全级别（月/周/日 ≥60，60m/30m >65）买点汇总到企微机器人。"""
    if body.target_date:
        try:
            datetime.strptime(body.target_date[:10], "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=422, detail="target_date 需为 YYYY-MM-DD")

    from ..wecom.pushers import eod_bsp_digest

    if body.dry_run:
        return await asyncio.to_thread(
            eod_bsp_digest.push_eod_buy_digest,
            body.target_date,
            force=body.force,
            dry_run=True,
            trigger="manual_api",
        )

    if body.ensure_bsp:
        from ..tasks import watchdog as watchdog_mod

        return await asyncio.to_thread(
            watchdog_mod.run_bsp_eod_push,
            body.target_date,
            trigger="manual_api",
            force=body.force,
            ensure_bsp=True,
        )

    return await asyncio.to_thread(
        eod_bsp_digest.push_eod_buy_digest,
        body.target_date,
        force=body.force,
        dry_run=False,
        trigger="manual_api",
    )
