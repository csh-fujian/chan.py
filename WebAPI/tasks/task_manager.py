"""进程内任务管理器（design D13）。

- ``record``：同步执行一次任务并落 ``task_run``（日终链路按顺序调用；异常不吞，
  标记 failed 后原样抛出）。
- ``submit``：异步入队后立即返回 run id；同 kind 按 ``PER_KIND_CONCURRENCY``
  限流，任务函数在 ``asyncio.to_thread`` 中执行，避免阻塞事件循环。
- ``subscribe`` / ``unsubscribe``：SSE 订阅者（队列上限 200，满时丢最旧）；
  任务状态变化时向所有队列推送 run 字典。
- ``start`` / ``stop``：启动时清理上次进程遗留的 running 行，启停队列消费协程。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from . import task_store

log = logging.getLogger("tasks.manager")

PER_KIND_CONCURRENCY: dict[str, int] = {
    "kl_ingest": 1,
    "kl_ingest_eod_rest": 1,
    "bsp_eod": 1,
    "bsp_eod_push": 1,
    "strategy_eod": 1,
    "news_fetch": 1,
    "signal_sync": 1,
    "outcome_eval": 1,
    # Phase 3 Task 3.2：预测 T+N 评估（与信号结果评估同样串行）。
    "prediction_eval": 1,
    "alert_eod": 1,
    # Phase 2 日频底座快照：各自串行（单次采集即可，不与自身并发）。
    "market_snapshot": 1,
    "sector_snapshot": 1,
    "money_flow_snapshot": 1,
    "factor_snapshot": 1,
    # Phase 6 Task 6.1：市场风格判定（只读当日底座表 + 情绪判定）。
    "style_judge": 1,
}

# 模块级运行时状态：事件循环、队列、调度协程、每类型信号量、在飞任务
_subscribers: list[asyncio.Queue] = []
# 单个订阅者的队列上限：非消费订阅者不得无限增长内存。
SUBSCRIBER_QUEUE_SIZE = 200
_queue: asyncio.Queue | None = None
_queue_loop: asyncio.AbstractEventLoop | None = None
_dispatcher: asyncio.Task | None = None
_semaphores: dict[str, asyncio.Semaphore] = {}
_inflight: set[asyncio.Task] = set()
_loop: asyncio.AbstractEventLoop | None = None


# ---- 订阅（SSE）----

def subscribe() -> asyncio.Queue:
    """注册一个有界状态变化订阅队列（满时丢最旧，见 ``_fanout``）。"""
    queue: asyncio.Queue = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
    _subscribers.append(queue)
    return queue


def unsubscribe(queue: asyncio.Queue) -> None:
    """注销订阅队列（不存在时静默忽略）。"""
    try:
        _subscribers.remove(queue)
    except ValueError:
        pass


def _offer(queue: asyncio.Queue, run: dict) -> None:
    """向单个订阅队列投递最新状态；满则丢最旧，绝不让订阅者拖慢生产者。"""
    try:
        queue.put_nowait(run)
        return
    except asyncio.QueueFull:
        pass
    try:
        queue.get_nowait()
    except asyncio.QueueEmpty:
        pass
    try:
        queue.put_nowait(run)
    except asyncio.QueueFull:
        log.warning("任务订阅队列已满，丢弃事件: run_id=%s", run.get("id"))


def _fanout(run: dict) -> None:
    """在事件循环线程内把 run 字典放入所有订阅队列（有界，永不抛出）。"""
    for queue in list(_subscribers):
        _offer(queue, run)


def _publish(run_id: int | None) -> None:
    """状态变化 → 读取最新 run 并推送（无订阅者或无 PG 时为空操作）。"""
    if run_id is None or not _subscribers:
        return
    try:
        run = task_store.get_run(run_id)
    except Exception:
        log.exception("读取任务状态失败: %s", run_id)
        return
    if run is None:
        return
    loop = _loop
    if loop is None or loop.is_closed():
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
    try:
        loop.call_soon_threadsafe(_fanout, run)
    except RuntimeError:  # 事件循环已关闭
        pass


# ---- 执行 ----

def _limit(kind: str) -> int:
    """该类型的并发上限（未配置的类型默认 1）。"""
    try:
        return max(1, int(PER_KIND_CONCURRENCY.get(kind, 1)))
    except (TypeError, ValueError):
        return 1


def _semaphore_for(kind: str) -> asyncio.Semaphore:
    semaphore = _semaphores.get(kind)
    if semaphore is None:
        semaphore = asyncio.Semaphore(_limit(kind))
        _semaphores[kind] = semaphore
    return semaphore


def _fallback_run(kind: str, status: str, params: dict | None) -> dict:
    """无 PG 时返回的 run 字典（与 task_store 行字典同形）。"""
    return {
        "id": None,
        "kind": kind,
        "status": status,
        "progress": 0,
        "params": params or {},
        "error": None,
        "started_at": None,
        "ended_at": None,
    }


def _final_run(
    kind: str,
    params: dict | None,
    run_id: int | None,
    status: str,
) -> dict:
    if run_id is not None:
        run = task_store.get_run(run_id)
        if run is not None:
            return run
    return _fallback_run(kind, status, params)


def _execute_run(
    kind: str,
    fn: Callable[[int], Any],
    params: dict | None,
    run_id: int | None,
    *,
    honor_cancel: bool,
) -> dict:
    """认领 running → ``fn(run_id)`` → 落终态；异常写 failed 后原样抛出。"""
    claimed: bool | None = True
    if run_id is not None:
        try:
            claimed = task_store.start_run(run_id)
        except Exception:
            log.exception("任务状态更新失败，继续执行: id=%s", run_id)
            claimed = True
        _publish(run_id)
        if honor_cancel and claimed is not True:
            if claimed is None:
                # PG 不可达：无法确认是否已取消，宁可执行也不能静默丢任务
                log.warning(
                    "PG 不可达，无法认领任务，继续执行: id=%s kind=%s", run_id, kind
                )
            else:
                try:
                    run = task_store.get_run(run_id)
                except Exception:
                    log.exception("读取任务状态失败，继续执行: id=%s", run_id)
                    run = None
                if run is not None and run.get("status") == "cancelled":
                    log.info("任务已取消，跳过执行: id=%s kind=%s", run_id, kind)
                    return _final_run(kind, params, run_id, "cancelled")
                # 非 queued 且非 cancelled（历史状态/竞态）同样不能丢任务
                log.warning(
                    "任务状态不是 queued（%s），继续执行: id=%s kind=%s",
                    (run or {}).get("status"),
                    run_id,
                    kind,
                )

    try:
        result = fn(run_id if run_id is not None else 0)
    except Exception as e:
        # 先落失败终态再原样抛出，调用方（日终链路）仍能看到原始异常
        if run_id is not None:
            try:
                task_store.finish_run(run_id, "failed", repr(e))
            except Exception:
                log.exception("任务失败状态写入失败: id=%s", run_id)
        _publish(run_id)
        raise

    # 任务函数以 {"skipped": "原因"}（或 skipped_reason）表达「无工作可做」：
    # 落 skipped 而非 succeeded。只认非空字符串——alert_engine.run_eod() 的
    # skipped 是「跳过的规则/标的数量」，数字不能误判成任务级跳过。
    skip_reason = None
    if isinstance(result, dict):
        for key in ("skipped_reason", "skipped"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                skip_reason = value.strip()
                break
    status = "skipped" if skip_reason else "succeeded"
    if run_id is not None:
        task_store.finish_run(run_id, status, skip_reason)
    _publish(run_id)
    return _final_run(kind, params, run_id, status)


def record(
    kind: str,
    fn: Callable[[int], Any],
    params: dict | None = None,
) -> dict:
    """同步执行一次任务：建 run → ``fn(run_id)`` → 落终态，返回 run 字典。

    无 PG 时 ``create_run`` 返回 None，``fn`` 仍以 ``0`` 作为 run id 执行。
    """
    run_id = task_store.create_run(kind, params)
    _publish(run_id)
    return _execute_run(kind, fn, params, run_id, honor_cancel=False)


async def submit(
    kind: str,
    fn: Callable[[int], Any],
    params: dict | None = None,
) -> int | None:
    """入队后立即返回 run id；工作协程按同类型并发上限在线程中执行。

    无 PG（``create_run`` 返回 None）时不入队、不推送，直接返回 None——
    调用方据此返回 503，避免「接口失败但后台仍执行」。
    """
    run_id = task_store.create_run(kind, params)
    if run_id is None:
        return None
    _publish(run_id)
    queue = _ensure_runtime()
    await queue.put((kind, fn, params, run_id))
    return run_id


async def cancel(run_id: int) -> bool:
    """取消排队中的任务；成功时向订阅者推送最新 run 状态。

    ``task_store.cancel_run`` 与 ``get_run`` 都是阻塞 IO，放进线程执行；
    推送在事件循环线程内直接用 ``_fanout``（仅 ``put_nowait``）。
    """
    cancelled = await asyncio.to_thread(task_store.cancel_run, run_id)
    if not cancelled:
        return False
    run = await asyncio.to_thread(task_store.get_run, run_id)
    if run is not None:
        _fanout(run)
    return True


# ---- 队列与生命周期 ----

def _ensure_runtime() -> asyncio.Queue:
    """确保当前事件循环拥有队列与调度协程（submit 在 start 之前也可用）。"""
    global _queue, _queue_loop, _dispatcher
    loop = asyncio.get_running_loop()
    if _queue is None or _queue_loop is not loop:
        _queue = asyncio.Queue()
        _queue_loop = loop
        _semaphores.clear()
        _inflight.clear()
    if (
        _dispatcher is None
        or _dispatcher.done()
        or _dispatcher.get_loop() is not loop
    ):
        _dispatcher = asyncio.create_task(_dispatch_loop(_queue))
    return _queue


async def _dispatch_loop(queue: asyncio.Queue) -> None:
    """取出作业并为每个作业派生一个受信号量约束的执行协程。"""
    while True:
        job = await queue.get()
        task = asyncio.create_task(_run_job(job))
        _inflight.add(task)
        task.add_done_callback(_inflight.discard)


async def _run_job(job: tuple) -> None:
    kind, fn, params, run_id = job
    async with _semaphore_for(kind):
        try:
            await asyncio.to_thread(
                _execute_run, kind, fn, params, run_id, honor_cancel=True
            )
        except Exception:
            log.exception("任务执行失败: kind=%s id=%s", kind, run_id)


async def start() -> None:
    """启动管理器：清理上次进程遗留的 running 行，并启动队列消费协程。"""
    global _loop
    loop = asyncio.get_running_loop()
    if _loop is not None and _loop is not loop:
        # 换事件循环（典型场景：测试多次 asyncio.run），丢弃旧循环绑定的对象
        _semaphores.clear()
        _inflight.clear()
    _loop = loop
    try:
        stale = task_store.mark_stale_running_failed()
        if stale:
            log.info("已将 %d 条遗留 running 任务标记为 failed", stale)
    except Exception:
        log.exception("清理遗留 running 任务失败")
    _ensure_runtime()


async def stop() -> None:
    """停止管理器：取消调度协程与在飞任务（无法中断已进入线程的任务函数）。"""
    global _dispatcher, _loop
    dispatcher = _dispatcher
    _dispatcher = None
    if dispatcher is not None and not dispatcher.done():
        dispatcher.cancel()
        try:
            await dispatcher
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("任务调度协程异常退出")

    pending = list(_inflight)
    _inflight.clear()
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    _semaphores.clear()
    _loop = None
