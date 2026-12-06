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

# 无 PG 时任务无法台账化，手动灌数也不可用。
_NO_PG = "数据库未配置"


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
        raise HTTPException(status_code=503, detail="数据库未配置")
    if not await asyncio.to_thread(health_store.is_available):
        raise HTTPException(status_code=503, detail="数据库不可用")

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


async def _ensure_ingest_ready() -> list[str]:
    """PG / DuckDB 可用性检查，返回库内现有 ``K_DAY/QFQ`` 代码。"""
    if not PG_DSN:
        raise HTTPException(status_code=503, detail=_NO_PG)
    if not await asyncio.to_thread(task_store.is_available):
        raise HTTPException(status_code=503, detail=_NO_PG)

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
    ``K_DAY/QFQ``，未知代码返回 422（``{detail, unknown}``）。
    """
    existing = await _ensure_ingest_ready()
    existing_set = set(existing)

    wanted, invalid = _normalize_wanted(body.codes if body else None)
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

    run_id = await task_manager.submit(
        "kl_ingest",
        eod.run_kl_ingest,
        params={"codes": wanted},
    )
    return {"task_run_id": run_id}


__all__ = ["router"]
