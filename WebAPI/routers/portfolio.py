# -*- coding: utf-8 -*-
"""组合（持仓账本）路由。

权限：读 ``menu:portfolio``，写 ``portfolio:manage``。

- 账户：``GET/POST /accounts``、``PUT/DELETE /accounts/{id}``
- 成交：``GET/POST /accounts/{id}/trades``、``DELETE /trades/{id}``
- 导入：``POST /accounts/{id}/import`` → ``{valid, errors, imported, dry_run}``
  （可带 ``import_id`` 幂等；同 id 不同内容 409）
- 持仓：``GET /accounts/{id}/positions`` → ``{positions, summary}``
- 逐信号：``GET /accounts/{id}/signals?from=&to=``（按 ``signal_event_id`` 聚合）
- 现金：``GET/POST /accounts/{id}/cash``（成交自动记流水；手工仅存取）

无 PG：读接口返回空集合，写接口 503 ``{"detail": "数据库未配置"}``（
``portfolio_store.is_available()`` 探针）。错误映射：``ValueError`` → 422、
唯一键冲突 → 409、CHECK 约束 → 400。所有 store/行情调用经
``asyncio.to_thread``，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import logging

import psycopg2
from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth import require_perm
from ..portfolio import portfolio_store, service

router = APIRouter(prefix="/api/portfolio", tags=["portfolio"])
log = logging.getLogger("portfolio.router")

_READ = require_perm("menu:portfolio")
_WRITE = require_perm("portfolio:manage")

_NO_PG = "数据库未配置"
_DB_UNREACHABLE = "数据库不可达"


def _unavailable_detail() -> str:
    """503 细节：空 DSN 是未配置，已配置 DSN 但连接/读取失败是不可达。"""
    return _NO_PG if not portfolio_store.PG_DSN else _DB_UNREACHABLE


def _map_error(exc: Exception) -> HTTPException:
    """业务/数据库异常 → HTTP 状态（422 / 409 / 400 / 503）。"""
    if isinstance(exc, portfolio_store.StoreUnavailable):
        return HTTPException(status_code=503, detail=_unavailable_detail())
    if isinstance(exc, portfolio_store.ImportConflict):
        return HTTPException(status_code=409, detail=str(exc) or "导入内容冲突")
    if isinstance(exc, psycopg2.errors.UniqueViolation):
        return HTTPException(status_code=409, detail="名称已存在")
    if isinstance(exc, psycopg2.errors.CheckViolation):
        return HTTPException(status_code=400, detail="数据校验失败")
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail=str(exc) or "参数非法")
    return HTTPException(status_code=500, detail="组合服务内部错误")


async def _call(fn, *args, **kwargs):
    """在线程池执行阻塞实现并统一映射异常。"""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 统一在边界映射
        mapped = _map_error(exc)
        if mapped.status_code >= 500:
            log.exception("组合接口内部错误: %s", fn.__name__)
        raise mapped from exc


async def _require_available() -> None:
    """写接口前置：PG 不可用直接 503（不进入业务写入）。"""
    available = await asyncio.to_thread(portfolio_store.is_available)
    if not available:
        raise HTTPException(status_code=503, detail=_unavailable_detail())


async def _require_account(account_id: int) -> dict:
    account = await _call(service.get_account, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    return account


def _empty_valuation() -> dict:
    return {
        "positions": [],
        "summary": {
            "cash": 0.0,
            "market_value": 0.0,
            "total_assets": 0.0,
            "total_pnl": 0.0,
            "realized_pnl_total": 0.0,
            "unrealized_pnl": 0.0,
            "position_count": 0,
        },
    }


async def _pg_available() -> bool:
    """读接口统一的一次 PG 探针；不可用直接返回空集合，不再逐表连接。"""
    return await asyncio.to_thread(portfolio_store.is_available)


# ---- 账户 ----

@router.get("/accounts")
async def list_accounts(user: dict = Depends(_READ)):
    return await _call(service.list_accounts)


@router.post("/accounts")
async def create_account(body: dict, user: dict = Depends(_WRITE)):
    await _require_available()
    return await _call(service.create_account, body)


@router.put("/accounts/{account_id}")
async def update_account(
    account_id: int, body: dict, user: dict = Depends(_WRITE)
):
    await _require_available()
    account = await _call(service.update_account, account_id, body)
    if account is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    return account


@router.delete("/accounts/{account_id}")
async def delete_account(account_id: int, user: dict = Depends(_WRITE)):
    await _require_available()
    deleted = await _call(service.delete_account, account_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="账户不存在")
    return {"success": True}


# ---- 成交 ----

@router.get("/accounts/{account_id}/trades")
async def list_trades(
    account_id: int,
    limit: int = Query(500, ge=1, le=2000),
    user: dict = Depends(_READ),
):
    """成交列表（扁平数组，按交易日/id 升序）。

    ``limit`` 默认 500、上限 2000，避免长账本一次性下发；返回结构保持数组以
    向后兼容既有前端。PG 不可用只探测一次，直接返回空列表。
    """
    if not await _pg_available():
        return []
    await _require_account(account_id)
    return await _call(service.list_trades, account_id, limit)


@router.post("/accounts/{account_id}/trades")
async def create_trade(account_id: int, body: dict, user: dict = Depends(_WRITE)):
    await _require_available()
    await _require_account(account_id)
    return await _call(service.add_trade, account_id, body)


@router.delete("/trades/{trade_id}")
async def delete_trade(trade_id: int, user: dict = Depends(_WRITE)):
    await _require_available()
    deleted = await _call(service.delete_trade, trade_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="成交不存在")
    return {"success": True}


# ---- 导入 ----

@router.post("/accounts/{account_id}/import")
async def import_trades(account_id: int, body: dict, user: dict = Depends(_WRITE)):
    """CSV 批量导入：先整批校验（含顺序超卖模拟），任一行失败则一行不写。"""
    await _require_available()
    await _require_account(account_id)
    csv_text = body.get("csv")
    if not isinstance(csv_text, str):
        raise HTTPException(status_code=422, detail="csv 必须是文本")
    import_id = body.get("import_id")
    if import_id is not None and not isinstance(import_id, str):
        raise HTTPException(status_code=422, detail="import_id 必须是文本")
    return await _call(
        service.import_csv_text,
        account_id,
        csv_text,
        bool(body.get("dry_run")),
        (import_id or "").strip() or None,
    )


# ---- 持仓 ----

@router.get("/accounts/{account_id}/positions")
async def get_positions(account_id: int, user: dict = Depends(_READ)):
    # PG 不可用只探测一次，直接返回零汇总；有 PG 但账户不存在 → 404。
    if not await _pg_available():
        return _empty_valuation()
    await _require_account(account_id)
    return await _call(service.valuations, account_id)


@router.get("/accounts/{account_id}/signals")
async def signal_pnl(
    account_id: int,
    from_date: str = Query("", alias="from"),
    to: str = "",
    user: dict = Depends(_READ),
):
    """逐信号盈亏（仅统计 signal_event_id 非空的成交；按成交日区间过滤）。"""
    if not await _pg_available():
        return []
    await _require_account(account_id)
    return await _call(
        service.signals,
        account_id,
        (from_date or "").strip(),
        (to or "").strip(),
    )


# ---- 现金 ----

@router.get("/accounts/{account_id}/cash")
async def list_cash(account_id: int, user: dict = Depends(_READ)):
    if not await _pg_available():
        return []
    await _require_account(account_id)
    return await _call(service.list_cash, account_id)


@router.post("/accounts/{account_id}/cash")
async def add_cash(account_id: int, body: dict, user: dict = Depends(_WRITE)):
    await _require_available()
    await _require_account(account_id)
    return await _call(service.add_cash, account_id, body)
