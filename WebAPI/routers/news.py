# -*- coding: utf-8 -*-
"""新闻接口（Phase 2 Task 6）。

- ``GET /api/news``：登录可读；按代码/来源/日期过滤，``limit`` 截断到 1..500，
  代码归一为 ``sh./sz.``（非法代码返回空列表）；无 PG 时 store 自身降级为 []。
- ``POST /api/news/refresh``：需 ``menu:data``；代码截断到 10 个、``days`` 夹取
  1..7，经 ``task_manager.record("news_fetch", ...)`` 同步执行并返回汇总；
  未配置 PG → 503。

所有阻塞 store/采集调用经 ``asyncio.to_thread``，避免阻塞事件循环。
"""

from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import get_current_user, require_perm
from ..config import PG_DSN
from ..news import news_service, news_store
from ..news.context import normalize_code
from ..tasks import task_manager

router = APIRouter(prefix="/api/news", tags=["news"])

_REFRESH = require_perm("menu:data")

MAX_LIST_LIMIT = 500
MAX_REFRESH_CODES = 10
MAX_REFRESH_DAYS = 7


class RefreshBody(BaseModel):
    codes: Optional[list[str]] = None
    days: Optional[int] = None


def _clamp_limit(value: int) -> int:
    return max(1, min(int(value), MAX_LIST_LIMIT))


def _clamp_days(value: Optional[int]) -> int:
    if value is None:
        return max(1, min(int(news_service.NEWS_LOOKBACK_DAYS), MAX_REFRESH_DAYS))
    return max(1, min(int(value), MAX_REFRESH_DAYS))


def _clean_codes(codes: Optional[list[str]]) -> Optional[list[str]]:
    """``None`` 保持全市场语义；显式列表去空并截断到开发样本上限。"""
    if codes is None:
        return None
    cleaned = [str(code).strip() for code in codes if str(code).strip()]
    return cleaned[:MAX_REFRESH_CODES]


@router.get("")
async def list_news(
    code: str = "",
    source: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int = 100,
    user: dict = Depends(get_current_user),
):
    """新闻列表（发布时间倒序；非法代码返回空列表）。"""
    raw_code = (code or "").strip()
    query_code = normalize_code(raw_code) if raw_code else ""
    if raw_code and not query_code:
        return []
    return await asyncio.to_thread(
        news_store.list_news,
        code=query_code,
        source=(source or "").strip(),
        date_from=(date_from or "").strip(),
        date_to=(date_to or "").strip(),
        limit=_clamp_limit(limit),
    )


@router.post("/refresh")
async def refresh_news(
    body: Optional[RefreshBody] = None,
    user: dict = Depends(_REFRESH),
):
    """手动触发新闻采集（需 ``menu:data``），返回 ``{fetched, inserted, failed_dates}``。"""
    if not PG_DSN:
        raise HTTPException(status_code=503, detail="数据库未配置")
    if not await asyncio.to_thread(news_store.is_available):
        raise HTTPException(status_code=503, detail="数据库不可用")

    codes = _clean_codes(body.codes if body is not None else None)
    days = _clamp_days(body.days if body is not None else None)
    summary: dict = {
        "fetched": 0,
        "inserted": 0,
        "failed_dates": [],
    }

    def _run(run_id: int) -> dict:
        result = news_service.refresh(codes, days)
        summary.update(result)
        return result

    await asyncio.to_thread(
        task_manager.record,
        "news_fetch",
        _run,
        {"codes": codes, "days": days},
    )
    return summary
