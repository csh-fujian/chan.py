# -*- coding: utf-8 -*-
"""
System 路由 — 权限管理 API（用户/角色/权限，design D2）+ LLM 供应商预设管理（kline-page-change design D8.1）。

权限管理读接口挂 require_menu_system（menu:system）、写接口挂 require_manage（manage），
数据源为 B 套 RBAC（system_store）；LLM 供应商接口保持现状（require_manage）。
"""

import asyncio
import logging
import re
import time
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..alerts import alert_store
from ..auth import hash_password, require_manage, require_menu_system
from ..data import get_manager
from ..llm_client import LLMError, complete
from ..llm_store import (
    activate_provider,
    create_provider,
    delete_provider,
    get_provider,
    list_providers,
    resolve_llm_config,
    update_provider,
)
from ..config import get_llm_env, get_llm_usage_config
from ..llm_usage_store import current_month, list_usage, month_cost, month_summary
from ..news import news_store
from ..notify import route_store
from ..notify.channels import CHANNELS
from ..portfolio import portfolio_store
from ..review import review_store
from ..screening import screener_store
from ..signals import kl_reader
from ..system_store import (
    bind_role_users,
    create_role,
    create_user,
    delete_role,
    delete_user,
    list_permissions,
    list_role_users,
    list_roles,
    list_users,
    set_password,
    update_role,
    update_user,
)
from ..tasks import task_store

router = APIRouter(prefix="/api/system", tags=["system"])

log = logging.getLogger("system.doctor")

# 月份参数必须严格为 YYYY-MM（拒绝 2026-1 这类宽松写法；再校验月份取值）。
_MONTH_PATTERN = re.compile(r"^\d{4}-\d{2}$")


def _check_date_param(value: str, name: str) -> str:
    """日期查询参数校验（YYYY-MM-DD），非法 → 422。"""
    if not value:
        return value
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{name} 需为 YYYY-MM-DD 日期")
    return value


def _check_month_param(value: str) -> str:
    """月份查询参数校验（严格 YYYY-MM，年份 ≤ 9998），空串表示当前月；非法 → 422。"""
    if not value:
        return value
    if not _MONTH_PATTERN.match(value):
        raise HTTPException(status_code=422, detail="month 需为 YYYY-MM 格式")
    try:
        datetime.strptime(value, "%Y-%m")
    except ValueError:
        raise HTTPException(status_code=422, detail="month 需为 YYYY-MM 格式")
    if int(value[:4]) > 9998:
        # 9999-12 的次月初为 10000 年，超出 datetime 支持范围。
        raise HTTPException(status_code=422, detail="month 年份需不超过 9998")
    return value


# ---- 系统诊断（Phase 4 Task 4） ----
# 每段独立探测并 try/except：任何一段失败只让该段不可用，/doctor 本身始终 200。

_RECENT_FAILED_LIMIT = 50
_RUNNING_LIMIT = 100


def _error_detail(section: str, exc: Exception, message: str = "探测失败") -> str:
    """记录原始异常（仅日志），对外只返回受控类别，避免泄露堆栈/连接串。"""
    log.warning("诊断 %s 失败: %s", section, exc)
    return message


def _pg_unavailable_detail() -> str:
    """区分「未配置」与「配置了但连不上」，供 PG 依赖段复用。"""
    return "PG 不可达" if task_store.PG_DSN else "PG 未配置"


def _doctor_pg() -> dict:
    if not task_store.PG_DSN:
        return {"ok": False, "detail": "PG 未配置"}
    try:
        ok = bool(task_store.is_available())
        return {
            "ok": ok,
            "detail": "PostgreSQL 连接正常" if ok else "PG 不可达",
        }
    except Exception as e:  # noqa: BLE001 - 单段降级
        return {"ok": False, "detail": _error_detail("PG", e)}


def _doctor_duckdb() -> dict:
    """先验证库文件可打开：缺失/不可读 → ok=false；可读但无日线 → ok=true + null。"""
    try:
        conn = kl_reader._connect()
        conn.close()
    except Exception as e:  # noqa: BLE001 - 单段降级
        return {
            "ok": False,
            "latest_bar": None,
            "detail": _error_detail("DuckDB", e, "DuckDB 不可用"),
        }

    try:
        latest = kl_reader.latest_daily_bar_date()
    except Exception as e:  # noqa: BLE001 - 单段降级
        return {"ok": False, "latest_bar": None, "detail": _error_detail("DuckDB", e)}

    return {
        "ok": True,
        "latest_bar": latest,
        "detail": "" if latest else "无日线数据",
    }


def _doctor_llm(pg_ok: bool) -> dict:
    # PG 不可达时不调用 resolve_llm_config（其 _get_pg_conn 会抛 503）：
    # 只按环境变量判定，未配置则明确「依赖 PG，无法判定」。
    if not pg_ok:
        env = get_llm_env()
        # 与 resolve_llm_config 的 env 兜底口径一致：base_url+model 即已配置
        # （api_key 可空，兼容本地无需鉴权的端点）。
        if env.get("base_url") and env.get("model"):
            return {
                "configured": True,
                "provider": "env",
                "model": env["model"],
                "detail": "",
            }
        return {
            "configured": False,
            "provider": "",
            "model": "",
            "detail": (
                "依赖 PG，无法判定"
                if task_store.PG_DSN
                else "PG 未配置，LLM 仅能靠 env"
            ),
        }

    try:
        cfg = resolve_llm_config()
    except Exception as e:  # noqa: BLE001 - 单段降级
        return {
            "configured": False,
            "provider": "",
            "model": "",
            "detail": _error_detail("LLM", e),
        }

    if not cfg:
        return {
            "configured": False,
            "provider": "",
            "model": "",
            "detail": "LLM 未配置",
        }
    return {
        "configured": True,
        "provider": str(cfg.get("provider") or ""),
        "model": str(cfg.get("model") or ""),
        "detail": "",
    }


def _doctor_data_sources(pg_ok: bool) -> dict:
    try:
        rows = get_manager().health()
        # 健康表在 PG 不可达时静默返回 []，需结合 PG 探测区分「空表」与「读不到」
        if not rows and not pg_ok:
            return {"ok": False, "detail": _pg_unavailable_detail(), "items": []}
        items = [
            {
                "provider": row.get("provider") or "",
                "api_name": row.get("api_name") or "",
                "consecutive_failures": int(row.get("consecutive_failures") or 0),
                "breaker_open_until": row.get("breaker_open_until"),
                "last_error": row.get("last_error"),
            }
            for row in rows
        ]
        return {"ok": True, "detail": "", "items": items}
    except Exception as e:  # noqa: BLE001 - 单段降级
        return {"ok": False, "detail": _error_detail("数据源", e), "items": []}


def _doctor_notify(pg_ok: bool) -> dict:
    try:
        channels = [
            {"name": name, "configured": bool(channel.is_configured())}
            for name, channel in CHANNELS.items()
        ]
        if not pg_ok:
            return {
                "ok": False,
                "detail": _pg_unavailable_detail(),
                "channels": channels,
                "routes_enabled": 0,
                "recent_failed": 0,
            }
        routes = route_store.list_routes()
        failed = route_store.list_deliveries(
            status="failed", limit=_RECENT_FAILED_LIMIT
        )
        return {
            "ok": True,
            "detail": "",
            "channels": channels,
            "routes_enabled": sum(1 for route in routes if route.get("enabled")),
            "recent_failed": len(failed),
        }
    except Exception as e:  # noqa: BLE001 - 单段降级
        return {
            "ok": False,
            "detail": _error_detail("通知", e),
            "channels": [],
            "routes_enabled": 0,
            "recent_failed": 0,
        }


def _doctor_tasks(pg_ok: bool) -> dict:
    try:
        # 0/0 不能显示为绿色：PG 不可达时直接判失败
        if not pg_ok or not task_store.is_available():
            return {
                "ok": False,
                "detail": _pg_unavailable_detail(),
                "running": 0,
                "recent_failed": 0,
            }
        running = task_store.list_runs(status="running", limit=_RUNNING_LIMIT)
        failed = task_store.list_runs(status="failed", limit=_RECENT_FAILED_LIMIT)
        return {
            "ok": True,
            "detail": "",
            "running": len(running),
            "recent_failed": len(failed),
        }
    except Exception as e:  # noqa: BLE001 - 单段降级
        return {
            "ok": False,
            "detail": _error_detail("任务", e),
            "running": 0,
            "recent_failed": 0,
        }


def _feature_flags() -> dict:
    stores = {
        "portfolio": portfolio_store,
        "review": review_store,
        "news": news_store,
        "screening": screener_store,
        "alerts": alert_store,
    }
    flags: dict[str, bool] = {}
    for name, store in stores.items():
        try:
            flags[name] = bool(store.is_available())
        except Exception:  # noqa: BLE001 - 单项降级
            flags[name] = False
    return flags


def _build_doctor_report() -> dict:
    pg = _doctor_pg()
    pg_ok = bool(pg["ok"])
    return {
        "checked_at": int(time.time() * 1000),
        "pg": pg,
        "duckdb": _doctor_duckdb(),
        "llm": _doctor_llm(pg_ok),
        "data_sources": _doctor_data_sources(pg_ok),
        "notify": _doctor_notify(pg_ok),
        "tasks": _doctor_tasks(pg_ok),
        "features": _feature_flags(),
    }


@router.get("/doctor")
async def system_doctor(current_user: dict = Depends(require_manage)):
    """系统诊断聚合：PG/DuckDB/LLM/数据源/通知/任务/功能开关，各段独立降级。"""
    return await asyncio.to_thread(_build_doctor_report)


# ---- LLM 供应商预设（全部挂 get_current_user + manage 权限，design D8.1） ----

class LlmProviderCreate(BaseModel):
    name: str
    base_url: str
    api_key: str
    model: str


class LlmProviderUpdate(BaseModel):
    name: str
    base_url: str
    model: str
    api_key: Optional[str] = None


class LlmTestBody(BaseModel):
    id: Optional[int] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None


@router.get("/llm")
async def llm_list(current_user: dict = Depends(require_manage)):
    """供应商预设列表（api_key 脱敏：仅尾 4 位）。"""
    return list_providers()


@router.post("/llm")
async def llm_create(body: LlmProviderCreate, current_user: dict = Depends(require_manage)):
    """新增供应商预设。"""
    return create_provider(body.name, body.base_url, body.api_key, body.model)


@router.post("/llm/test")
async def llm_test(body: LlmTestBody, current_user: dict = Depends(require_manage)):
    """
    测试连接：有 id 用该预设，否则有字段用字段（覆盖当前解析结果），否则用当前激活解析结果。
    返回 {ok, detail}（成功或供应商错误原文）。
    """
    if body.id is not None:
        prov = get_provider(body.id)
        if prov is None:
            raise HTTPException(status_code=404, detail=f"LLM provider {body.id} not found")
        cfg = {
            "base_url": prov["base_url"],
            "api_key": prov["api_key"],
            "model": prov["model"],
            "provider": prov["name"],
        }
    elif body.base_url or body.api_key or body.model:
        base = resolve_llm_config() or {"base_url": "", "api_key": "", "model": ""}
        cfg = {
            "base_url": body.base_url or base["base_url"],
            "api_key": body.api_key if body.api_key is not None else base["api_key"],
            "model": body.model or base["model"],
            "provider": base.get("provider", ""),
        }
    else:
        resolved = resolve_llm_config()
        if resolved is None:
            return {"ok": False, "detail": "LLM 未配置"}
        cfg = resolved

    if not cfg.get("base_url") or not cfg.get("model"):
        return {"ok": False, "detail": "LLM 未配置"}

    try:
        complete("", "ping", get_llm_env()["timeout"], config=cfg, scene="test")
        return {"ok": True, "detail": "连接成功"}
    except LLMError as e:
        return {"ok": False, "detail": str(e)}


@router.get("/llm/usage")
async def llm_usage(
    month: str = Query(""),
    scene: str = Query(""),
    limit: int = Query(100, ge=1, le=1000),
    current_user: dict = Depends(require_manage),
):
    """LLM 用量明细 + 月度汇总（month 缺省当前本地月，scene 可选过滤）。"""
    month = _check_month_param(month) or current_month()
    items, summary = await asyncio.gather(
        asyncio.to_thread(list_usage, month=month, scene=scene, limit=limit),
        asyncio.to_thread(month_summary, month),
    )
    return {"month": month, "items": items, "summary": summary}


@router.get("/llm/usage/summary")
async def llm_usage_summary(
    month: str = Query(""), current_user: dict = Depends(require_manage)
):
    """LLM 月度汇总：总成本/总次数 + 按场景、按模型分组。"""
    month = _check_month_param(month) or current_month()
    summary = await asyncio.to_thread(month_summary, month)
    return {"month": month, **summary}


@router.get("/llm/budget")
async def llm_budget(current_user: dict = Depends(require_manage)):
    """当月成本与预算（budget<=0 表示未配置/不限，exceeded 恒为 False）。"""
    month = current_month()
    cost = await asyncio.to_thread(month_cost, month)
    budget = get_llm_usage_config()["monthly_budget"]
    return {
        "month": month,
        "cost": cost,
        "budget": budget,
        "exceeded": budget > 0 and cost >= budget,
    }


@router.put("/llm/{provider_id}")
async def llm_update(
    provider_id: int,
    body: LlmProviderUpdate,
    current_user: dict = Depends(require_manage),
):
    """更新供应商预设；api_key 留空表示不修改。"""
    ok = update_provider(
        provider_id, body.name, body.base_url, body.model, body.api_key
    )
    if not ok:
        raise HTTPException(status_code=404, detail=f"LLM provider {provider_id} not found")
    return {"success": True}


@router.post("/llm/{provider_id}/activate")
async def llm_activate(provider_id: int, current_user: dict = Depends(require_manage)):
    """激活预设（事务内先全部置 false 再置目标 true，active 唯一）。"""
    ok = activate_provider(provider_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"LLM provider {provider_id} not found")
    return {"success": True}


@router.delete("/llm/{provider_id}")
async def llm_delete(provider_id: int, current_user: dict = Depends(require_manage)):
    """删除预设。"""
    ok = delete_provider(provider_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"LLM provider {provider_id} not found")
    return {"success": True}


# ---- 用户管理（design D2） ----

class UserCreate(BaseModel):
    username: str = Field(min_length=1)
    nickname: str = ""
    password: str = Field(min_length=1)
    role: str = Field(min_length=1)


class UserUpdate(BaseModel):
    nickname: Optional[str] = None
    role: Optional[str] = None
    status: Optional[Literal["active", "disabled"]] = None


class ResetPasswordBody(BaseModel):
    password: str = Field(min_length=1)


@router.get("/users")
async def system_users(
    username: str = Query(""),
    role: str = Query(""),
    status: Literal["active", "disabled", ""] = Query(""),
    created_from: str = Query(""),
    created_to: str = Query(""),
    current_user: dict = Depends(require_menu_system),
):
    """用户条件查询（username 模糊 / role code 精确 / status / 创建日期区间，AND 组合，不分页）。"""
    _check_date_param(created_from, "created_from")
    _check_date_param(created_to, "created_to")
    return list_users(
        username=username,
        role_code=role,
        status=status,
        created_from=created_from,
        created_to=created_to,
    )


@router.post("/users")
async def system_create_user(
    body: UserCreate, current_user: dict = Depends(require_manage)
):
    """新建用户（密码 bcrypt 落库；用户名重复 → 409）。"""
    return create_user(
        username=body.username,
        nickname=body.nickname,
        password_hash=hash_password(body.password),
        role_code=body.role,
    )


@router.put("/users/{user_id}")
async def system_update_user(
    user_id: int, body: UserUpdate, current_user: dict = Depends(require_manage)
):
    """更新用户（昵称/角色/状态局部更新）；admin 用户不可停用、不可改出 admin 角色。"""
    update_user(
        user_id,
        nickname=body.nickname,
        role_code=body.role,
        status=body.status,
    )
    return {"success": True}


@router.delete("/users/{user_id}")
async def system_delete_user(
    user_id: int, current_user: dict = Depends(require_manage)
):
    """删除用户；admin 用户 → 403。"""
    delete_user(user_id)
    return {"success": True}


@router.post("/users/{user_id}/reset-password")
async def system_reset_password(
    user_id: int, body: ResetPasswordBody, current_user: dict = Depends(require_manage)
):
    """重置密码（管理员输入新密码，非空；原密码即失效）。"""
    set_password(user_id, hash_password(body.password))
    return {"success": True, "id": user_id}


# ---- 角色管理（design D2） ----

class RoleCreate(BaseModel):
    name: str = Field(min_length=1)
    code: str = Field(min_length=1)
    description: str = ""
    perms: Optional[list[str]] = None


class RoleUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    perms: Optional[list[str]] = None


class RoleUsersBody(BaseModel):
    user_ids: list[int]


@router.get("/roles")
async def system_roles(
    name: str = Query(""),
    current_user: dict = Depends(require_menu_system),
):
    """角色列表（name 模糊），返回 user_count / perms / is_admin。"""
    return list_roles(name=name)


@router.get("/roles/{role_id}/users")
async def system_role_users(
    role_id: int, current_user: dict = Depends(require_menu_system)
):
    """角色下已绑定用户列表（字段同用户条件查询）。"""
    return list_role_users(role_id)


@router.put("/roles/{role_id}/users")
async def system_bind_role_users(
    role_id: int, body: RoleUsersBody, current_user: dict = Depends(require_manage)
):
    """批量绑定：user_ids 中用户的角色全部改为本角色（覆盖式单角色，原角色自动解除）。"""
    bind_role_users(role_id, body.user_ids)
    return {"success": True}


@router.post("/roles")
async def system_create_role(
    body: RoleCreate, current_user: dict = Depends(require_manage)
):
    """新建角色（code 重复 → 409）；默认 perms 为空集合。"""
    return create_role(
        name=body.name, code=body.code, description=body.description, perms=body.perms
    )


@router.put("/roles/{role_id}")
async def system_update_role(
    role_id: int, body: RoleUpdate, current_user: dict = Depends(require_manage)
):
    """更新角色（name/description 局部）；携带 perms 时全量替换权限，admin 角色携带 perms → 403。"""
    update_role(
        role_id,
        name=body.name,
        description=body.description,
        perms=body.perms,
    )
    return {"success": True}


@router.delete("/roles/{role_id}")
async def system_delete_role(
    role_id: int, current_user: dict = Depends(require_manage)
):
    """删除角色；admin 角色 → 403；仍有用户绑定 → 409。"""
    delete_role(role_id)
    return {"success": True}


@router.get("/permissions")
async def system_permissions(current_user: dict = Depends(require_menu_system)):
    """权限清单（type→category：menu→菜单、button→管理），供权限配置页渲染勾选项。"""
    return list_permissions()