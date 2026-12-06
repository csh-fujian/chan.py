# -*- coding: utf-8 -*-
"""数据中心路由（Phase 2 Task 2 / Phase 4 Task 2，权限 ``menu:data``）。

- ``GET /api/data/sources/health``：数据源健康行（含熔断截止时间）；
- ``POST /api/data/sources/{provider}/{api_name}/reset-breaker``：管理员手动
  恢复熔断；无 PG 配置、PG 不可达返回 503，行不存在返回 404；
- ``GET /api/data/quotes?codes=``：透传管理器行情，返回 ``{quotes, provider}``；
  支持 A 股 / 港股 / 美股代码（``sz.000001,hk.00700,us.MSFT``），无法识别的
  代码由提供者忽略；代码数超过 200 返回 422；
- ``POST /api/data/ingest``：手动灌数（``kl_ingest`` 任务）。``codes`` 为空时
  灌 DuckDB 内全部 ``K_DAY/QFQ`` 代码；指定代码必须先归一（``markets``）且
  存在于 DuckDB，未知返回 422；已有同 kind 排队/运行任务返回 409。

无 PG 时健康接口返回 ``[]``（store 自身降级）；所有阻塞调用经
``asyncio.to_thread`` 避免阻塞事件循环。
"""

from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..auth import require_manage, require_perm
from ..config import PG_DSN
from ..data import health_store, manager
from ..markets import normalize_code
from ..tasks import eod, task_manager, task_store

router = APIRouter(prefix="/api/data", tags=["data"])

_READ = require_perm("menu:data")
_WRITE = require_manage

# 单次行情请求的代码上限：防止一次请求触发全市场 AkShare 快照或超大缓存键。
# 告警引擎可传更多代码，由管理器分块（见 manager.MAX_QUOTE_CODES）。
MAX_QUOTE_CODES = manager.MAX_QUOTE_CODES

# 手动灌数单次代码上限（与行情预览同口径）。
MAX_INGEST_CODES = 200

# PG 503 文案：区分「未配置」与「已配置但连不上」，便于运维定位。
_PG_MISSING = "PG 未配置"
_PG_UNREACHABLE = "PG 不可达"


class IngestRequest(BaseModel):
    """手动灌数请求体：``codes`` 省略或空列表表示库内全量代码。"""

    codes: Optional[list[str]] = None


def _split_codes(codes: str) -> list[str]:
    return [part.strip() for part in (codes or "").split(",") if part.strip()]


def _provider_of(quotes: dict[str, dict]) -> str | None:
    for quote in quotes.values():
        if isinstance(quote, dict) and quote.get("provider"):
            return str(quote["provider"])
    return None


@router.get("/sources/health")
async def data_sources_health(_user: dict = Depends(_READ)):
    """全部数据源健康行（无 PG 时为空列表）。"""
    return await asyncio.to_thread(manager.get_manager().health)


@router.post("/sources/{provider}/{api_name}/reset-breaker")
async def data_reset_breaker(
    provider: str,
    api_name: str,
    _user: dict = Depends(_WRITE),
):
    """清零连续失败、关闭熔断并清空错误；需要 ``manage`` 权限。

    无 PG 配置或 PG/健康表不可达返回 503；可达但没有该健康行返回 404。
    """
    if not PG_DSN:
        raise HTTPException(status_code=503, detail=_PG_MISSING)
    if not await asyncio.to_thread(health_store.is_available):
        raise HTTPException(status_code=503, detail=_PG_UNREACHABLE)

    changed = await asyncio.to_thread(
        manager.get_manager().reset, provider, api_name
    )
    if not changed:
        raise HTTPException(status_code=404, detail="未找到数据源健康记录")
    return {"success": True}


@router.get("/quotes")
async def data_quotes(
    codes: str = Query(
        default="",
        description=(
            f"逗号分隔，如 sz.000001,sh.600000,hk.00700,us.MSFT；"
            f"最多 {MAX_QUOTE_CODES} 个"
        ),
    ),
    _user: dict = Depends(_READ),
):
    """实时行情透传：``{quotes: {code: quote}, provider}``。

    代码数超过 200 返回 422，避免一次请求触发全市场快照或超大缓存键。
    """
    wanted = _split_codes(codes)
    if not wanted:
        return {"quotes": {}, "provider": None}
    if len(wanted) > MAX_QUOTE_CODES:
        raise HTTPException(
            status_code=422,
            detail=f"codes 最多 {MAX_QUOTE_CODES} 个",
        )

    quotes = await asyncio.to_thread(
        manager.get_manager().get_quotes, wanted
    )
    return {"quotes": quotes, "provider": _provider_of(quotes)}


def _normalize_wanted(raw_codes: list[str] | None) -> tuple[list[str], list[str]]:
    """输入代码 → （归一后的去重列表, 无法归一的原始代码）。"""
    normalized: list[str] = []
    invalid: list[str] = []
    for raw in raw_codes or []:
        text = str(raw or "").strip()
        if not text:
            continue
        code = normalize_code(text)
        if not code:
            if text not in invalid:
                invalid.append(text)
            continue
        if code not in normalized:
            normalized.append(code)
    return normalized, invalid


async def _ensure_pg() -> None:
    """任务台账依赖 PG：未配置或不可达时手动灌数不可用。"""
    if not PG_DSN:
        raise HTTPException(status_code=503, detail=_PG_MISSING)
    if not await asyncio.to_thread(task_store.is_available):
        raise HTTPException(status_code=503, detail=_PG_UNREACHABLE)


async def _list_ingest_codes() -> list[str]:
    """DuckDB 内现有 ``K_DAY/QFQ`` 代码；缺失/为空时 503。"""
    existing = await asyncio.to_thread(eod._list_daily_codes)
    if isinstance(existing, dict) or not existing:
        raise HTTPException(status_code=503, detail="DuckDB 无 K_DAY/QFQ 股票")
    return list(existing)


async def _ensure_no_active_ingest() -> None:
    """同 kind 已有排队/运行任务时拒绝（避免重复拉取同一批日线）。"""
    for status in ("queued", "running"):
        runs = await asyncio.to_thread(task_store.list_runs, "kl_ingest", status, 1)
        if runs:
            raise HTTPException(
                status_code=409, detail="已有灌数任务在排队或运行，请稍后再试"
            )


@router.post("/ingest")
async def data_ingest(
    body: IngestRequest | None = None,
    _user: dict = Depends(_READ),
):
    """手动灌数：创建 ``kl_ingest`` 任务并返回 ``{task_run_id}``。

    ``codes`` 为空 → 全量；非空 → 归一后必须全部存在于 DuckDB 的
    ``K_DAY/QFQ``，未知代码返回 422（``{detail, unknown}``）。单次最多
    ``MAX_INGEST_CODES`` 个；配置了 ``KL_INGEST_CONFIG`` 时不能指定代码。
    """
    await _ensure_pg()

    raw_codes = body.codes if body else None
    wanted, invalid = _normalize_wanted(raw_codes)
    # 显式传了非空列表却全是空白：不能当成「未指定」走全量。
    if raw_codes and not wanted and not invalid:
        raise HTTPException(status_code=422, detail="codes 不能全为空白")
    if wanted and eod.KL_INGEST_CONFIG:
        raise HTTPException(
            status_code=409,
            detail="KL_INGEST_CONFIG 与手动指定代码不兼容",
        )
    if len(wanted) > MAX_INGEST_CODES:
        raise HTTPException(
            status_code=422,
            detail=f"codes 最多 {MAX_INGEST_CODES} 个",
        )

    existing_set = set(await _list_ingest_codes())
    unknown = list(invalid)
    for code in wanted:
        if code not in existing_set and code not in unknown:
            unknown.append(code)
    if unknown:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "存在不在 DuckDB K_DAY/QFQ 中的代码",
                "unknown": unknown,
            },
        )

    await _ensure_no_active_ingest()

    # 代码直接闭包传入任务：任务执行时即使 PG 回读失败，也不会退化成全量。
    run_id = await task_manager.submit(
        "kl_ingest",
        lambda rid: eod.run_kl_ingest(rid, codes=wanted),
        params={"codes": wanted},
    )
    if run_id is None:
        raise HTTPException(status_code=503, detail="任务创建失败：数据库不可用")
    return {"task_run_id": run_id}


__all__ = ["router"]
