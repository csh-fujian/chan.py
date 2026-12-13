# -*- coding: utf-8 -*-
"""选股路由（权限 ``menu:screener``，读写同码；本期不新增权限码）。

- ``GET /strategies``：五个内置策略（代码注册）的元数据与默认参数；
- ``POST /runs``：建 ``screening_run`` 后提交 ``screening`` 任务；未知策略/
  ``universe`` 422，无 PG 或 PG 不可达 503；
- ``GET /runs`` / ``GET /runs/{id}``：运行历史与「运行 + 结果明细」；读取前
  先按任务终态对齐遗留的 queued/running 行；
- ``POST /runs/{id}/promote``：一键加入自选/监控，返回
  ``{added, skipped, failed}``；自选依赖 ``add_stock`` 的幂等返回，监控先查
  ``list_monitoring`` 再创建；单只失败只进 ``failed``，不中断整批。

无 PG 时读接口返回空集合（详情 404），写接口 503 ``{"detail": "数据库未配置"}``；
PG 已配置但不可达时写接口 503 ``{"detail": "数据库不可用"}``。
所有 store/行情调用经 ``asyncio.to_thread``，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query

from .. import monitor_store, watchlist_store
from ..auth import require_perm
from ..config import PG_DSN
from ..disclaimer import DISCLAIMER
from ..screening import factors, runner, screener_store
from ..screening.strategies import STRATEGIES
from ..tasks import task_manager

log = logging.getLogger("screener.router")

router = APIRouter(prefix="/api/screener", tags=["screener"])

_READ = require_perm("menu:screener")
_NO_PG = "数据库未配置"
_PG_DOWN = "数据库不可用"

# 推广监控是「查重 → 创建」的复合操作：进程内串行化，避免并发两次
# promote 都通过查重后各建一条同代码监控（PG 侧无唯一约束）。
_PROMOTE_LOCK = threading.Lock()

# 列表轮询触发的全量对齐节流：最多每 60s 一次（详情只对齐单条运行）。
_RECONCILE_INTERVAL_SECONDS = 60.0
_LAST_RECONCILE_AT = 0.0
_RECONCILE_LOCK = threading.Lock()


def _reconcile_runs_throttled() -> int:
    """列表读取前的全量对齐（模块级节流，避免逐次轮询放大成 N+1 连接）。"""
    global _LAST_RECONCILE_AT
    now = time.monotonic()
    with _RECONCILE_LOCK:
        if now - _LAST_RECONCILE_AT < _RECONCILE_INTERVAL_SECONDS:
            return 0
        _LAST_RECONCILE_AT = now
    return screener_store.reconcile_stale_runs()


def _require_pg() -> None:
    if not PG_DSN:
        raise HTTPException(status_code=503, detail=_NO_PG)


async def _require_pg_available() -> None:
    """PG 已配置但不可达时 503（写接口不能静默降级）。"""
    _require_pg()
    if not await asyncio.to_thread(screener_store.is_available):
        raise HTTPException(status_code=503, detail=_PG_DOWN)


def _run_or_404(run_id: int) -> dict:
    run = screener_store.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="选股运行不存在")
    return run


def _positive_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


@router.get("/strategies")
async def screener_strategies(_user: dict = Depends(_READ)):
    """内置策略列表（key/name/description/params_schema/defaults）。"""
    return [
        {
            "key": spec.key,
            "name": spec.name,
            "description": spec.description,
            "params_schema": spec.params_schema,
            "defaults": spec.defaults,
        }
        for spec in STRATEGIES.values()
    ]


@router.post("/runs")
async def screener_create_run(body: dict, _user: dict = Depends(_READ)):
    """新建运行并提交后台任务；先建 run 再 submit，便于前端立即轮询。"""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="请求体必须是对象")
    strategy_key = str(body.get("strategy_key") or "")
    if strategy_key not in STRATEGIES:
        raise HTTPException(
            status_code=422,
            detail=f"未知选股策略：{strategy_key or '（空）'}",
        )

    params = body.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise HTTPException(status_code=422, detail="params 必须是对象")
    universe = body.get("universe")
    if universe is None:
        universe = "computed"
    elif universe != "computed":
        raise HTTPException(
            status_code=422, detail="universe 仅支持 computed"
        )

    await _require_pg_available()
    run_id = await asyncio.to_thread(
        screener_store.create_run,
        strategy_key,
        params,
        universe,
        date.today().isoformat(),
    )
    if run_id is None:
        raise HTTPException(status_code=503, detail=_NO_PG)

    try:
        task_run_id = await task_manager.submit(
            "screening",
            lambda _task_run_id: runner.run_run(run_id),
            {**params, "run_id": run_id},
        )
    except Exception as e:
        await asyncio.to_thread(
            screener_store.finish_run, run_id, "failed", 0, str(e)
        )
        raise HTTPException(status_code=500, detail=f"提交选股任务失败: {e}")

    if task_run_id is None:
        # 任务台账创建失败（无 PG）：submit 未入队，run 没有 task_run_id 可对齐，
        # 必须就地标记 failed，否则会永久停在 queued（reconcile 只处理有 task id 的行）。
        error = "任务创建失败：数据库不可用"
        await asyncio.to_thread(
            screener_store.finish_run, run_id, "failed", 0, error
        )
        raise HTTPException(status_code=503, detail=error)

    await asyncio.to_thread(
        screener_store.set_task_run_id, run_id, task_run_id
    )

    return {"run_id": run_id, "task_run_id": task_run_id}


@router.get("/runs")
async def screener_list_runs(
    limit: int = Query(20, ge=1, le=200),
    _user: dict = Depends(_READ),
):
    """最近运行（created_at DESC, id DESC）；无 PG 返回空列表。"""
    await asyncio.to_thread(_reconcile_runs_throttled)
    return await asyncio.to_thread(screener_store.list_runs, limit)


@router.get("/runs/{run_id}")
async def screener_get_run(run_id: int, _user: dict = Depends(_READ)):
    """运行详情 + 结果明细；运行不存在 404。只对齐该运行，避免全表 N+1。"""
    await asyncio.to_thread(screener_store.reconcile_run, run_id)
    run = await asyncio.to_thread(_run_or_404, run_id)
    items = await asyncio.to_thread(screener_store.list_items, run_id)
    # Phase 5 验收：选股结论必须带统一免责声明（WebAPI/disclaimer.py 唯一来源）。
    return {**run, "items": items, "disclaimer": DISCLAIMER}


@router.post("/runs/{run_id}/promote")
async def screener_promote_run(
    run_id: int, body: dict, _user: dict = Depends(_READ)
):
    """把运行结果一键加入自选（watchlist）或监控（monitor），幂等计数。"""
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="请求体必须是对象")
    target = str(body.get("target") or "")
    if target not in ("watchlist", "monitor"):
        raise HTTPException(
            status_code=422, detail="target 仅支持 watchlist / monitor"
        )
    await _require_pg_available()

    await asyncio.to_thread(_run_or_404, run_id)
    items = await asyncio.to_thread(screener_store.list_items, run_id)
    run_codes = [str(item.get("code")) for item in items if item.get("code")]

    requested = body.get("codes")
    if requested is None:
        codes = run_codes
    elif not isinstance(requested, list):
        raise HTTPException(status_code=422, detail="codes 必须是数组")
    else:
        wanted = {str(code) for code in requested}
        # 只推广该运行内存在的代码，保持结果顺序（评分降序）。
        codes = [code for code in run_codes if code in wanted]

    if target == "watchlist":
        folder_id = _positive_int(body.get("folder_id"))
        if folder_id is None:
            raise HTTPException(
                status_code=422, detail="加入自选需要正整数 folder_id"
            )
        return await asyncio.to_thread(_promote_watchlist, folder_id, codes)

    group_id = body.get("group_id")
    if group_id is not None:
        group_id = _positive_int(group_id)
        if group_id is None:
            raise HTTPException(
                status_code=422, detail="group_id 必须是正整数"
            )
    return await asyncio.to_thread(_promote_monitor, codes, group_id)


def _promote_watchlist(folder_id: int, codes: list[str]) -> dict:
    """逐只加入自选；``add_stock`` 对重复返回 False，据此计数跳过。

    单只失败只记入 ``failed``，不中断整批。
    """
    added = 0
    skipped = 0
    failed: list[str] = []
    for code in codes:
        try:
            if watchlist_store.add_stock(folder_id, code):
                added += 1
            else:
                skipped += 1
        except Exception as e:
            log.warning("加入自选失败 %s: %s", code, e)
            failed.append(code)
    return {"added": added, "skipped": skipped, "failed": failed}


def _promote_monitor(codes: list[str], group_id: int | None) -> dict:
    """按最新日线收盘价建监控；已监控/无价格跳过，单只失败不中断整批。

    查重与创建在同一临界区内完成（``_PROMOTE_LOCK``），并发 promote 也
    不会为同一代码创建两条 monitoring 记录。
    """
    added = 0
    skipped = 0
    failed: list[str] = []
    if not codes:
        return {"added": added, "skipped": skipped, "failed": failed}

    with _PROMOTE_LOCK:
        bars = factors.load_bars(codes, days=1) or {}
        monitoring = monitor_store.list_monitoring() or []
        existing = {
            str(row.get("code"))
            for row in monitoring
            if row.get("status", "monitoring") == "monitoring"
        }
        today = date.today().isoformat()

        for code in codes:
            try:
                if code in existing:
                    skipped += 1
                    continue
                code_bars = bars.get(code) or []
                price = None
                if code_bars:
                    price = code_bars[-1].get("close")
                if price is None:
                    skipped += 1
                    continue
                created = monitor_store.create_monitor(
                    code, "K_DAY", float(price), today, group_id
                )
                if created:
                    added += 1
                    existing.add(code)
                else:
                    skipped += 1
            except Exception as e:
                log.warning("加入监控失败 %s: %s", code, e)
                failed.append(code)
    return {"added": added, "skipped": skipped, "failed": failed}
