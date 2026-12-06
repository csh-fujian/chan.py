"""大盘复盘接口（Phase 3 Task 5）。

权限：读与生成均需 ``menu:review``（生成属于该菜单下的显式操作）。

- ``GET /api/review/latest?market=cn``：最新一篇复盘；没有则 404；
- ``GET /api/review?from=&to=&market=&limit=``：历史列表（交易日倒序）；
- ``POST /api/review/generate {date?, use_llm?}``：同步生成并落库/推送，
  经 ``task_manager.record("market_review", ...)`` 留台账。

无 PG：读接口返回空（latest 404），写接口 503（``review_store.is_available``）。
所有阻塞 store/生成调用经 ``asyncio.to_thread``，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from ..auth import require_perm
from ..review import review_store, service
from ..tasks import task_manager

router = APIRouter(prefix="/api/review", tags=["review"])
log = logging.getLogger("review.router")

_READ = require_perm("menu:review")
_GENERATE = require_perm("menu:review")

MAX_LIST_LIMIT = 500
_NO_PG = "数据库不可用"


class GenerateBody(BaseModel):
    date: Optional[str] = None
    use_llm: Optional[bool] = None


def _clamp_limit(value: int) -> int:
    return max(1, min(int(value), MAX_LIST_LIMIT))


@router.get("/latest")
async def latest_review(
    market: str = "cn",
    user: dict = Depends(_READ),
):
    """最新一篇复盘；PG 不可用/尚无数据均按「没有」返回 404。"""
    rows = await asyncio.to_thread(
        review_store.list_reviews, market=market or "cn", limit=1
    )
    if not rows:
        raise HTTPException(status_code=404, detail="暂无复盘")
    return rows[0]


@router.get("")
async def list_reviews(
    from_date: str = Query("", alias="from"),
    to: str = "",
    market: str = "cn",
    limit: int = 60,
    user: dict = Depends(_READ),
):
    """复盘历史（交易日倒序；无 PG 返回空列表）。"""
    return await asyncio.to_thread(
        review_store.list_reviews,
        from_=(from_date or "").strip(),
        to=(to or "").strip(),
        market=(market or "cn").strip() or "cn",
        limit=_clamp_limit(limit),
    )


@router.post("/generate")
async def generate_review(
    body: Optional[GenerateBody] = None,
    user: dict = Depends(_GENERATE),
):
    """同步生成复盘（含推送），返回生成结果。"""
    if not await asyncio.to_thread(review_store.is_available):
        raise HTTPException(status_code=503, detail=_NO_PG)

    payload = body or GenerateBody()
    trade_date = (payload.date or "").strip() or None
    result: dict = {}

    def _run(run_id: int) -> dict:
        generated = service.generate(
            trade_date, market="cn", use_llm=payload.use_llm
        )
        result.update(generated)
        return generated

    try:
        await asyncio.to_thread(
            task_manager.record,
            "market_review",
            _run,
            {"date": trade_date, "use_llm": payload.use_llm},
        )
    except review_store.StoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=_NO_PG) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=str(exc) or "参数非法"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 边界统一映射，避免裸 500
        log.exception("复盘生成失败")
        raise HTTPException(status_code=500, detail="复盘生成失败") from exc

    return result
