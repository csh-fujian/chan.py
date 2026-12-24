# ruff: noqa: BLE001
"""后台任务守护进程（Task Watchdog Daemon）。

职责：
1. **后台循环存活守护**：托管 ``WebAPI/app.py::_lifespan`` 的后台协程，巡检发现
   已启用但未启动或异常退出的循环时自动拉起（连续快速崩溃指数退避）。
2. **逾期任务主动补执行**：主程序启动短暂延迟后及每个巡检周期，按依赖顺序检查
   数据同步与定时任务（``kl_ingest`` → ``bsp_eod`` → ``strategy_eod`` →
   ``eod_post`` → ``news_fetch`` → ``meta_sync``）；若发现 DuckDB 水位落后于
   应有交易日或已过定时点但当日未成功，主动发起执行并落 ``task_run`` 台账。

并发与防重入：
- 进程内巡检由 ``asyncio.Lock`` 串行化，不重叠跑多轮；
- 单个任务经线程锁 + ``task_store`` 活跃状态双保险防重入；
- 同一 ``(task_key, target_date)`` 失败或上游未就绪时受冷却期与日上限约束，
  避免在非窗口/上游故障时频繁刷接口。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any

from ChanAnalyse.Common.CEnum import KL_TYPE
from ChanAnalyse.DataAPI import IngestUtil

from ..signals import kl_reader
from . import eod, news as news_task, task_manager, task_store

log = logging.getLogger("tasks.watchdog")


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "off", "no")


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return float(default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    if value != value or value in (float("inf"), float("-inf")):
        return float(default)
    return max(minimum, value)


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    return max(minimum, value)


# ---- 环境变量配置（模块级常量，便于测试 monkeypatch）----
WATCHDOG_ENABLED = _env_flag("WATCHDOG_ENABLED", True)
WATCHDOG_STARTUP_DELAY_SECONDS = _env_float(
    "WATCHDOG_STARTUP_DELAY_SECONDS", 5.0, minimum=0.0
)
WATCHDOG_INTERVAL_SECONDS = _env_float(
    "WATCHDOG_INTERVAL_SECONDS", 300.0, minimum=1.0
)
WATCHDOG_RETRY_COOLDOWN_SECONDS = _env_float(
    "WATCHDOG_RETRY_COOLDOWN_SECONDS", 1800.0, minimum=0.0
)
WATCHDOG_MAX_RETRIES_PER_DAY = _env_int(
    "WATCHDOG_MAX_RETRIES_PER_DAY", 3, minimum=1
)
WATCHDOG_META_SYNC_ENABLED = _env_flag("WATCHDOG_META_SYNC_ENABLED", True)
BSP_RETENTION_PRUNE_ENABLED = _env_flag("BSP_RETENTION_PRUNE_ENABLED", True)

# 循环连续崩溃退避（秒）与存活重置阈值
_LOOP_BACKOFF_BASE_SECONDS = 10.0
_LOOP_BACKOFF_MAX_SECONDS = 300.0
_LOOP_HEALTHY_SECONDS = 60.0

# 进程内任务互斥锁（定时循环与守护进程共享；无 PG 环境下也防并发）
_LOCKS_GUARD = threading.Lock()
_LOCAL_LOCKS: dict[str, threading.Lock] = {}


def _get_lock(kind: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCAL_LOCKS.get(kind)
        if lock is None:
            lock = threading.Lock()
            _LOCAL_LOCKS[kind] = lock
        return lock


def _acquire_lock(kind: str) -> threading.Lock | None:
    lock = _get_lock(kind)
    return lock if lock.acquire(blocking=False) else None


def _is_locally_locked(kind: str) -> bool:
    with _LOCKS_GUARD:
        lock = _LOCAL_LOCKS.get(kind)
    return bool(lock is not None and lock.locked())


# ---------------------------------------------------------------- 日历与时间


def _parse_hhmm(hhmm: str, default: tuple[int, int] = (16, 30)) -> tuple[int, int]:
    """解析 ``HH:MM``；非法时回退 ``default``。"""
    try:
        hour, minute = (int(x) for x in str(hhmm).split(":"))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(hhmm)
        return hour, minute
    except (TypeError, ValueError):
        log.warning("时间 %r 非法，回退 %02d:%02d", hhmm, default[0], default[1])
        return default


def _at_time(now: datetime, hhmm: str) -> datetime:
    hour, minute = _parse_hhmm(hhmm)
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _is_trading_day(d: date) -> bool:
    """是否 A 股交易日；日历不可用或超出覆盖上限时失败开放（工作日 True）。"""
    cal = None
    try:
        cal = IngestUtil.get_calendar()
    except Exception as e:
        log.warning("读取交易日历失败，按工作日兜底: %s", e)
        return d.weekday() < 5
    if cal is None:
        return d.weekday() < 5

    last = getattr(cal, "last_session", None)
    if last is not None:
        try:
            last_date = last.date() if hasattr(last, "date") else last
            if last_date is not None and d > last_date:
                return d.weekday() < 5
        except Exception:
            pass

    try:
        return bool(cal.is_session(d.isoformat()))
    except Exception as e:
        log.warning("判定交易日失败（%s），按工作日兜底: %s", d, e)
        return d.weekday() < 5


def _previous_workday(d: date) -> date:
    cur = d - timedelta(days=1)
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur


def _latest_workday_on_or_before(d: date) -> date:
    cur = d
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur


def _previous_session_str(cal, d_str: str, fallback_date: date) -> str:
    if cal is not None:
        try:
            import pandas as pd

            prev = cal.previous_session(pd.Timestamp(d_str))
            return prev.strftime("%Y-%m-%d")
        except Exception:
            pass
    return _previous_workday(fallback_date).isoformat()


def expected_daily_bar_date(
    now: datetime | None = None,
    ingest_at: str | None = None,
) -> str:
    """推算当前时刻 DuckDB 应具备的最新日线日期（``YYYY-MM-DD``）。

    先走 ``IngestUtil.expected_latest_time_key(K_DAY)``；若当日在 ``ingest_at``
    之前（例如 15:30~15:35 之间），回退至上一交易日，避免在定时灌数前抢跑。
    日历不可用时按工作日兜底。
    """
    current = now or datetime.now()
    ingest_hm = ingest_at or eod.KL_INGEST_AT
    today_str = current.date().isoformat()
    ingest_dt = _at_time(current, ingest_hm)

    cal = None
    expected_key = None
    try:
        cal = IngestUtil.get_calendar()
        expected_key = IngestUtil.expected_latest_time_key(
            KL_TYPE.K_DAY, cal=cal, now=current
        )
    except Exception as e:
        log.warning("推算应有日线日期失败，按工作日兜底: %s", e)

    if expected_key:
        expected_date = str(expected_key)[:10]
        if expected_date == today_str and current < ingest_dt:
            return _previous_session_str(cal, today_str, current.date())
        return expected_date

    # 兜底：无交易日历时按工作日 + ingest_at 推算
    if current.weekday() < 5:
        if current >= ingest_dt:
            return today_str
        return _previous_workday(current.date()).isoformat()
    return _latest_workday_on_or_before(current.date()).isoformat()


# ---------------------------------------------------------------- 台账与执行封装


def _has_active_run(kind: str) -> bool:
    """任务是否在执行/排队中（本地锁 ∪ PG task_run queued/running）。"""
    if _is_locally_locked(kind):
        return True
    for status in ("queued", "running"):
        try:
            runs = task_store.list_runs(kind, status, 1)
        except Exception:
            log.exception("查询活跃任务失败: kind=%s status=%s", kind, status)
            continue
        if runs:
            return True
    return False


def has_succeeded_for_date(kind: str, target_date: str) -> bool:
    """``kind`` 在 ``target_date`` 是否已有 ``succeeded`` 运行记录。"""
    return eod._has_succeeded_on_date(kind, target_date)


def _last_run_failed_for_date(kind: str, target_date: str) -> bool:
    """``target_date`` 对应的最近一条 ``task_run`` 是否为 ``failed``（部分写入断点自愈）。"""
    try:
        runs = task_store.list_runs(kind, "", 10)
    except Exception:
        log.exception("查询最近任务状态失败: kind=%s", kind)
        return False
    for run in runs or []:
        if eod._run_date_matches(run, target_date):
            return run.get("status") == "failed"
    return False


def _pending_post_steps(today: str) -> list[str]:
    return [
        kind
        for kind, _ in eod.POST_STEPS
        if not has_succeeded_for_date(kind, today)
    ]


def _any_active_post_step(kinds: list[str]) -> bool:
    return any(_has_active_run(kind) for kind in kinds)


def run_bsp_eod(day: str | None = None, *, trigger: str = "watchdog") -> dict | None:
    """执行一次买卖点日终补算并落 ``task_run(kind='bsp_eod')``。"""
    from .. import incremental_engine

    target_day = (day or date.today().isoformat())[:10]
    lock = _acquire_lock("bsp_eod")
    if lock is None:
        log.info("bsp_eod 已在运行，跳过本次触发 (%s)", trigger)
        return None
    try:
        def _fn(_run_id: int) -> dict:
            result = incremental_engine.run_eod_pipeline(day=target_day)
            failed = result.get("failed") or []
            if failed:
                log.warning(
                    "bsp_eod 存在 %d 条失败，不写当日完成标记 (%s)",
                    len(failed),
                    target_day,
                )
            else:
                incremental_engine.mark_eod_ok()
            log.info(
                "bsp_eod 完成 (%s): scanned=%s updated=%s failed=%s",
                target_day,
                result.get("scanned", 0),
                result.get("updated", 0),
                len(failed),
            )
            return result

        run = task_manager.record(
            "bsp_eod",
            _fn,
            {"trigger": trigger, "target_date": target_day},
        )
        if isinstance(run, dict) and run.get("status") == "succeeded":
            try:
                from ..wecom.pushers import eod_bsp_digest

                if (
                    eod_bsp_digest.EOD_BSP_PUSH_ENABLED
                    and has_succeeded_for_date("kl_ingest_eod_rest", target_day)
                    and not has_succeeded_for_date("bsp_eod_push", target_day)
                ):
                    run_bsp_eod_push(target_day, trigger="bsp_eod", ensure_bsp=False)
            except Exception:
                log.exception("bsp_eod 完成后触发高分买点推送失败 (%s)", target_day)
        return run
    finally:
        lock.release()


def run_bsp_retention_prune(
    target_date: str | None = None,
    *,
    trigger: str = "watchdog",
) -> dict | None:
    """执行一次 bsp_index 1 年窗口过期数据清理并落 ``task_run(kind='bsp_retention_prune')``。"""
    from .. import bsp_store

    target_day = (target_date or date.today().isoformat())[:10]
    lock = _acquire_lock("bsp_retention_prune")
    if lock is None:
        log.info("bsp_retention_prune 已在运行，跳过本次触发 (%s)", trigger)
        return None
    try:
        def _fn(_run_id: int) -> dict:
            result = bsp_store.prune_expired_bsp_index(as_of=target_day)
            log.info(
                "bsp_retention_prune 完成 (%s): cutoff=%s deleted=%s batches=%s",
                target_day,
                result.get("cutoff_date"),
                result.get("deleted", 0),
                result.get("batches", 0),
            )
            return result

        return task_manager.record(
            "bsp_retention_prune",
            _fn,
            {"trigger": trigger, "target_date": target_day},
        )
    finally:
        lock.release()


def run_bsp_eod_push(
    target_date: str | None = None,
    *,
    trigger: str = "watchdog",
    force: bool = False,
    ensure_bsp: bool = True,
) -> dict | None:
    """全级别 K 线加载完成后，补算目标 5 级别（按需）并推送高分买点到企微机器人。"""
    from .. import incremental_engine
    from ..wecom.pushers import eod_bsp_digest

    target_day = (target_date or date.today().isoformat())[:10]
    if not force and has_succeeded_for_date("bsp_eod_push", target_day):
        log.info("bsp_eod_push 当日已完成，跳过 (%s)", target_day)
        return None

    lock = _acquire_lock("bsp_eod_push")
    if lock is None:
        log.info("bsp_eod_push 已在运行，跳过本次触发 (%s)", trigger)
        return None
    try:
        if ensure_bsp:
            stale = incremental_engine.list_stale_keys(
                periods=list(eod_bsp_digest.TARGET_PERIODS),
                day=target_day,
            )
            if stale:
                if _has_active_run("bsp_eod"):
                    log.info(
                        "bsp_eod 正在运行且尚有 %d 个目标级别键待补算，延后推送 (%s)",
                        len(stale),
                        target_day,
                    )
                    return {"status": "waiting_bsp_eod", "target_date": target_day}
                bsp_lock = _acquire_lock("bsp_eod")
                if bsp_lock is None:
                    log.info("bsp_eod 锁被占用，延后推送 (%s)", target_day)
                    return {"status": "waiting_bsp_eod", "target_date": target_day}
                try:
                    log.info(
                        "bsp_eod_push 前补算目标级别买卖点: day=%s stale=%d",
                        target_day,
                        len(stale),
                    )
                    incremental_engine.catch_up(
                        periods=list(eod_bsp_digest.TARGET_PERIODS),
                        day=target_day,
                    )
                finally:
                    bsp_lock.release()

        def _fn(_run_id: int) -> dict:
            res = eod_bsp_digest.push_eod_buy_digest(
                target_day,
                force=force,
                trigger=trigger,
            )
            if not res.get("delivered"):
                raise RuntimeError("企微机器人未就绪或推送失败，等待重试")
            return res

        return task_manager.record(
            "bsp_eod_push",
            _fn,
            {"trigger": trigger, "target_date": target_day},
        )
    finally:
        lock.release()


def run_strategy_eod(
    target_date: str | None = None, *, trigger: str = "watchdog"
) -> dict | None:
    """执行一次策略日终扫描并落 ``task_run(kind='strategy_eod')``。"""
    from ..strategy_engines.scheduler import run_eod_tasks

    target_day = (target_date or date.today().isoformat())[:10]
    lock = _acquire_lock("strategy_eod")
    if lock is None:
        log.info("strategy_eod 已在运行，跳过本次触发 (%s)", trigger)
        return None
    try:
        def _fn(_run_id: int) -> dict:
            summaries = run_eod_tasks()
            summary = {
                "tasks": len(summaries),
                "scanned": sum(s.get("scanned", 0) for s in summaries),
                "updated": sum(s.get("updated", 0) for s in summaries),
                "failed": sum(len(s.get("failed", [])) for s in summaries),
            }
            log.info(
                "strategy_eod 完成 (%s): tasks=%s scanned=%s updated=%s failed=%s",
                target_day,
                summary["tasks"],
                summary["scanned"],
                summary["updated"],
                summary["failed"],
            )
            return summary

        return task_manager.record(
            "strategy_eod",
            _fn,
            {"trigger": trigger, "target_date": target_day},
        )
    finally:
        lock.release()


def run_news_fetch_guarded(
    target_date: str | None = None, *, trigger: str = "watchdog"
) -> dict | None:
    """受本地互斥锁保护的新闻采集补跑并落 ``task_run(kind='news_fetch')``。"""
    target_day = (target_date or date.today().isoformat())[:10]
    lock = _acquire_lock("news_fetch")
    if lock is None:
        log.info("news_fetch 已在运行，跳过本次触发 (%s)", trigger)
        return None
    try:
        return task_manager.record(
            "news_fetch",
            news_task.run_news_fetch,
            {"trigger": trigger, "target_date": target_day},
        )
    finally:
        lock.release()


# ---------------------------------------------------------------- 守护进程核心


class TaskWatchdog:
    """进程内后台任务守护进程：协程保活 + 逾期任务主动补跑。"""

    def __init__(self) -> None:
        self._loop_specs: dict[
            str, tuple[Callable[[], Awaitable[None]], Callable[[], bool]]
        ] = {}
        self._loop_tasks: dict[str, asyncio.Task] = {}
        self._loop_stats: dict[str, dict[str, Any]] = {}
        self._done_tasks_seen: set[int] = set()

        self._patrol_lock: asyncio.Lock | None = None
        self._patrol_lock_loop: asyncio.AbstractEventLoop | None = None
        self._patrol_task: asyncio.Task | None = None
        self._manual_patrol_tasks: set[asyncio.Task] = set()

        self._stopping = False
        self._running = False
        self._patrol_count = 0
        self._last_patrol_at: str | None = None

        self._attempts: dict[tuple[str, str], list[datetime]] = {}
        self._completed_in_memory: set[tuple[str, str]] = set()
        self._task_states: dict[str, dict[str, Any]] = {}

    def clear_loops(self) -> None:
        """清空已注册循环定义与运行时状态（供 lifespan 重入与测试隔离）。"""
        self._loop_specs.clear()
        self._loop_tasks.clear()
        self._loop_stats.clear()
        self._done_tasks_seen.clear()
        self._attempts.clear()
        self._completed_in_memory.clear()
        self._task_states.clear()
        self._patrol_count = 0
        self._last_patrol_at = None

    def register_loop(
        self,
        name: str,
        factory: Callable[[], Awaitable[None]],
        enabled_fn: Callable[[], bool],
    ) -> None:
        """注册受管后台循环。"""
        self._loop_specs[name] = (factory, enabled_fn)
        self._loop_stats.setdefault(
            name,
            {
                "enabled": bool(enabled_fn()),
                "running": False,
                "restarts": 0,
                "consecutive_failures": 0,
                "last_started_at": None,
                "last_restart_at": None,
                "last_exit_at": None,
                "last_error": None,
                "_last_started_mono": None,
                "_last_restart_mono": None,
            },
        )

    def _ensure_patrol_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._patrol_lock is None or self._patrol_lock_loop is not loop:
            self._patrol_lock = asyncio.Lock()
            self._patrol_lock_loop = loop
        return self._patrol_lock

    def _spawn_loop(self, name: str, factory: Callable[[], Awaitable[None]], *, is_restart: bool) -> None:
        now_iso = datetime.now().isoformat(timespec="seconds")
        now_mono = time.monotonic()
        task = asyncio.create_task(factory(), name=f"managed-{name}")
        self._loop_tasks[name] = task
        stat = self._loop_stats[name]
        stat["enabled"] = True
        stat["running"] = True
        stat["last_started_at"] = now_iso
        stat["_last_started_mono"] = now_mono
        if is_restart:
            stat["restarts"] = int(stat.get("restarts", 0)) + 1
            stat["last_restart_at"] = now_iso
            stat["_last_restart_mono"] = now_mono

    async def start(self) -> None:
        """启动全部已启用循环，并在启用守护时拉起巡检协程。"""
        self._stopping = False
        self._running = True
        self._ensure_patrol_lock()

        for name, (factory, enabled_fn) in self._loop_specs.items():
            enabled = bool(enabled_fn())
            stat = self._loop_stats[name]
            stat["enabled"] = enabled
            if not enabled:
                stat["running"] = False
                continue
            existing = self._loop_tasks.get(name)
            if existing is None or existing.done():
                self._spawn_loop(name, factory, is_restart=False)

        if WATCHDOG_ENABLED:
            self._patrol_task = asyncio.create_task(
                self._patrol_loop(), name="task-watchdog-patrol"
            )
        else:
            log.info("任务守护进程巡检已禁用 (WATCHDOG_ENABLED=0)")

    async def stop(self) -> None:
        """停止巡检协程、手动巡检与全部受管循环，并清理事件循环绑定对象。"""
        self._stopping = True
        self._running = False

        to_cancel: list[asyncio.Task] = []
        if self._patrol_task is not None and not self._patrol_task.done():
            to_cancel.append(self._patrol_task)
        self._patrol_task = None

        for task in list(self._manual_patrol_tasks):
            if not task.done():
                to_cancel.append(task)
        self._manual_patrol_tasks.clear()

        for task in list(self._loop_tasks.values()):
            if not task.done():
                to_cancel.append(task)

        for task in to_cancel:
            task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)

        for stat in self._loop_stats.values():
            stat["running"] = False
        self._loop_tasks.clear()
        self._done_tasks_seen.clear()
        self._patrol_lock = None
        self._patrol_lock_loop = None

    async def _patrol_loop(self) -> None:
        try:
            await asyncio.sleep(WATCHDOG_STARTUP_DELAY_SECONDS)
            while not self._stopping:
                try:
                    await self.patrol()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("守护进程巡检意外异常")
                await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            log.info("任务守护进程巡检循环已退出")
            raise

    async def _check_loops(self) -> list[dict[str, Any]]:
        """检查已注册循环存活状态；未启动或异常退出时按退避策略拉起。"""
        actions: list[dict[str, Any]] = []
        if self._stopping:
            return actions

        now_mono = time.monotonic()
        now_iso = datetime.now().isoformat(timespec="seconds")

        for name, (factory, enabled_fn) in self._loop_specs.items():
            enabled = bool(enabled_fn())
            stat = self._loop_stats[name]
            stat["enabled"] = enabled
            if not enabled:
                stat["running"] = False
                continue

            task = self._loop_tasks.get(name)
            if task is not None and not task.done():
                stat["running"] = True
                continue

            stat["running"] = False
            if task is None:
                self._spawn_loop(name, factory, is_restart=True)
                log.warning("守护进程拉起未启动的后台循环: %s", name)
                actions.append({"loop": name, "action": "started"})
                continue

            # 已退出任务：仅在首次看到该 task 实例结束时更新故障统计
            task_id = id(task)
            if task_id not in self._done_tasks_seen:
                self._done_tasks_seen.add(task_id)
                stat["last_exit_at"] = now_iso
                if task.cancelled():
                    stat["last_error"] = "cancelled"
                else:
                    try:
                        exc = task.exception()
                    except Exception as e:
                        exc = e
                    stat["last_error"] = repr(exc) if exc is not None else "exited"

                last_started = stat.get("_last_started_mono")
                if last_started is not None and (now_mono - last_started) >= _LOOP_HEALTHY_SECONDS:
                    stat["consecutive_failures"] = 1
                else:
                    stat["consecutive_failures"] = int(stat.get("consecutive_failures", 0)) + 1

            consecutive = int(stat.get("consecutive_failures", 1))
            last_restart = stat.get("_last_restart_mono")
            backoff = (
                min(_LOOP_BACKOFF_MAX_SECONDS, _LOOP_BACKOFF_BASE_SECONDS * (2 ** max(0, consecutive - 1)))
                if last_restart is not None
                else 0.0
            )
            if last_restart is not None and (now_mono - last_restart) < backoff:
                actions.append({
                    "loop": name,
                    "action": "backoff",
                    "backoff_seconds": round(backoff, 1),
                    "last_error": stat.get("last_error"),
                })
                continue

            self._spawn_loop(name, factory, is_restart=True)
            log.warning(
                "守护进程重启异常退出的后台循环: %s (consecutive=%d, error=%s)",
                name,
                consecutive,
                stat.get("last_error"),
            )
            actions.append({
                "loop": name,
                "action": "restarted",
                "error": stat.get("last_error"),
            })

        return actions

    def _can_attempt(
        self, task_key: str, target_date: str, now: datetime
    ) -> tuple[bool, str | None]:
        attempts = self._attempts.get((task_key, target_date), [])
        today_attempts = [ts for ts in attempts if ts.date() == now.date()]
        if len(today_attempts) >= WATCHDOG_MAX_RETRIES_PER_DAY:
            return False, "max_retries_reached"
        if attempts and (now - attempts[-1]).total_seconds() < WATCHDOG_RETRY_COOLDOWN_SECONDS:
            return False, "cooldown"
        return True, None

    def _record_attempt(self, task_key: str, target_date: str, now: datetime) -> None:
        self._attempts.setdefault((task_key, target_date), []).append(now)

    def _set_task_state(
        self,
        task_key: str,
        status: str,
        *,
        target_date: str | None = None,
        detail: str = "",
    ) -> None:
        self._task_states[task_key] = {
            "status": status,
            "target_date": target_date,
            "detail": detail,
            "checked_at": datetime.now().isoformat(timespec="seconds"),
        }

    async def _patrol_kl_ingest(self, now: datetime) -> tuple[dict[str, Any], bool, str]:
        expected_date = expected_daily_bar_date(now, eod.KL_INGEST_AT)
        if not eod.EOD_CHAIN_ENABLED:
            self._set_task_state("kl_ingest", "disabled", target_date=expected_date)
            return {"status": "disabled", "target_date": expected_date}, False, expected_date

        watermark = await asyncio.to_thread(kl_reader.latest_daily_bar_date)
        last_failed = await asyncio.to_thread(
            _last_run_failed_for_date, "kl_ingest", expected_date
        )
        need_ingest = (
            (watermark is None and bool(eod.KL_INGEST_CONFIG))
            or (watermark is not None and watermark < expected_date)
            or last_failed
        )
        if not need_ingest:
            self._set_task_state(
                "kl_ingest",
                "up_to_date",
                target_date=expected_date,
                detail=f"watermark={watermark}",
            )
            return {
                "status": "up_to_date",
                "target_date": expected_date,
                "watermark": watermark,
            }, False, expected_date

        if await asyncio.to_thread(_has_active_run, "kl_ingest"):
            self._set_task_state("kl_ingest", "already_active", target_date=expected_date)
            return {"status": "already_active", "target_date": expected_date}, False, expected_date

        ok, reason = self._can_attempt("kl_ingest", expected_date, now)
        if not ok:
            self._set_task_state("kl_ingest", reason or "cooldown", target_date=expected_date)
            return {"status": reason, "target_date": expected_date}, False, expected_date

        self._record_attempt("kl_ingest", expected_date, now)
        log.info(
            "守护进程主动发起 kl_ingest: expected_date=%s watermark=%s last_failed=%s",
            expected_date,
            watermark,
            last_failed,
        )
        succeeded = await eod._run_scheduled_ingest(
            {"trigger": "watchdog", "target_date": expected_date}
        )
        status = "triggered" if succeeded else "failed"
        self._set_task_state(
            "kl_ingest",
            status,
            target_date=expected_date,
            detail=f"watermark={watermark}",
        )
        return {
            "status": status,
            "target_date": expected_date,
            "watermark": watermark,
        }, succeeded, expected_date

    async def _patrol_bsp_eod(
        self,
        now: datetime,
        *,
        expected_date: str,
        kl_ingest_just_succeeded: bool,
        app_module: Any,
    ) -> dict[str, Any]:
        from .. import incremental_engine

        today = now.date().isoformat()
        bsp_enabled = bool(getattr(app_module, "BSP_CATCHUP_ENABLED", True))
        bsp_eod_at = str(getattr(app_module, "BSP_EOD_AT", "16:30"))
        if not bsp_enabled:
            self._set_task_state("bsp_eod", "disabled")
            return {"status": "disabled"}

        if _is_trading_day(now.date()) and now >= _at_time(now, bsp_eod_at):
            target_date = today
        elif kl_ingest_just_succeeded:
            target_date = expected_date
        else:
            self._set_task_state("bsp_eod", "not_due", target_date=today)
            return {"status": "not_due", "target_date": today}

        watermark = await asyncio.to_thread(kl_reader.latest_daily_bar_date)
        if watermark is None or watermark < target_date:
            self._set_task_state(
                "bsp_eod",
                "waiting_kline",
                target_date=target_date,
                detail=f"watermark={watermark}",
            )
            return {
                "status": "waiting_kline",
                "target_date": target_date,
                "watermark": watermark,
            }

        ok_at = incremental_engine.get_last_eod_ok_at()
        already_done = (
            (ok_at is not None and ok_at.date().isoformat() == target_date)
            or ("bsp_eod", target_date) in self._completed_in_memory
            or await asyncio.to_thread(has_succeeded_for_date, "bsp_eod", target_date)
        )
        if already_done:
            self._set_task_state("bsp_eod", "already_done", target_date=target_date)
            return {"status": "already_done", "target_date": target_date}

        if await asyncio.to_thread(_has_active_run, "bsp_eod"):
            self._set_task_state("bsp_eod", "already_active", target_date=target_date)
            return {"status": "already_active", "target_date": target_date}

        ok, reason = self._can_attempt("bsp_eod", target_date, now)
        if not ok:
            self._set_task_state("bsp_eod", reason or "cooldown", target_date=target_date)
            return {"status": reason, "target_date": target_date}

        self._record_attempt("bsp_eod", target_date, now)
        log.info("守护进程主动发起 bsp_eod: target_date=%s", target_date)
        run = await asyncio.to_thread(run_bsp_eod, target_date, trigger="watchdog")
        if isinstance(run, dict) and run.get("status") == "succeeded":
            self._completed_in_memory.add(("bsp_eod", target_date))
        self._set_task_state("bsp_eod", "triggered", target_date=target_date)
        return {"status": "triggered", "target_date": target_date}

    async def _patrol_bsp_eod_push(self, now: datetime) -> dict[str, Any]:
        from ..wecom.pushers import eod_bsp_digest

        today = now.date().isoformat()
        if not eod_bsp_digest.EOD_BSP_PUSH_ENABLED:
            self._set_task_state("bsp_eod_push", "disabled", target_date=today)
            return {"status": "disabled", "target_date": today}

        all_kl_done = await asyncio.to_thread(
            has_succeeded_for_date, "kl_ingest_eod_rest", today
        )
        if not all_kl_done:
            self._set_task_state("bsp_eod_push", "waiting_all_klines", target_date=today)
            return {"status": "waiting_all_klines", "target_date": today}

        already_done = (
            ("bsp_eod_push", today) in self._completed_in_memory
            or await asyncio.to_thread(has_succeeded_for_date, "bsp_eod_push", today)
        )
        if already_done:
            self._set_task_state("bsp_eod_push", "already_done", target_date=today)
            return {"status": "already_done", "target_date": today}

        if await asyncio.to_thread(_has_active_run, "bsp_eod_push"):
            self._set_task_state("bsp_eod_push", "already_active", target_date=today)
            return {"status": "already_active", "target_date": today}

        if await asyncio.to_thread(_has_active_run, "bsp_eod"):
            self._set_task_state("bsp_eod_push", "waiting_bsp_eod", target_date=today)
            return {"status": "waiting_bsp_eod", "target_date": today}

        ok, reason = self._can_attempt("bsp_eod_push", today, now)
        if not ok:
            self._set_task_state("bsp_eod_push", reason or "cooldown", target_date=today)
            return {"status": reason, "target_date": today}

        self._record_attempt("bsp_eod_push", today, now)
        log.info("守护进程主动发起 bsp_eod_push: target_date=%s", today)
        run = await asyncio.to_thread(
            run_bsp_eod_push, today, trigger="watchdog", ensure_bsp=True
        )
        if isinstance(run, dict) and run.get("status") == "waiting_bsp_eod":
            self._set_task_state("bsp_eod_push", "waiting_bsp_eod", target_date=today)
            return {"status": "waiting_bsp_eod", "target_date": today}
        if isinstance(run, dict) and run.get("status") == "succeeded":
            self._completed_in_memory.add(("bsp_eod_push", today))
        self._set_task_state("bsp_eod_push", "triggered", target_date=today)
        return {"status": "triggered", "target_date": today}

    async def _patrol_strategy_eod(
        self,
        now: datetime,
        *,
        expected_date: str,
        kl_ingest_just_succeeded: bool,
        app_module: Any,
    ) -> dict[str, Any]:
        today = now.date().isoformat()
        enabled = bool(getattr(app_module, "STRATEGY_SCAN_ENABLED", True))
        bsp_eod_at = str(getattr(app_module, "BSP_EOD_AT", "16:30"))
        if not enabled:
            self._set_task_state("strategy_eod", "disabled")
            return {"status": "disabled"}

        if _is_trading_day(now.date()) and now >= _at_time(now, bsp_eod_at):
            target_date = today
        elif kl_ingest_just_succeeded:
            target_date = expected_date
        else:
            self._set_task_state("strategy_eod", "not_due", target_date=today)
            return {"status": "not_due", "target_date": today}

        watermark = await asyncio.to_thread(kl_reader.latest_daily_bar_date)
        if watermark is None or watermark < target_date:
            self._set_task_state(
                "strategy_eod",
                "waiting_kline",
                target_date=target_date,
                detail=f"watermark={watermark}",
            )
            return {
                "status": "waiting_kline",
                "target_date": target_date,
                "watermark": watermark,
            }

        already_done = (
            ("strategy_eod", target_date) in self._completed_in_memory
            or await asyncio.to_thread(has_succeeded_for_date, "strategy_eod", target_date)
        )
        if already_done:
            self._set_task_state("strategy_eod", "already_done", target_date=target_date)
            return {"status": "already_done", "target_date": target_date}

        if await asyncio.to_thread(_has_active_run, "strategy_eod"):
            self._set_task_state("strategy_eod", "already_active", target_date=target_date)
            return {"status": "already_active", "target_date": target_date}

        ok, reason = self._can_attempt("strategy_eod", target_date, now)
        if not ok:
            self._set_task_state("strategy_eod", reason or "cooldown", target_date=target_date)
            return {"status": reason, "target_date": target_date}

        self._record_attempt("strategy_eod", target_date, now)
        log.info("守护进程主动发起 strategy_eod: target_date=%s", target_date)
        run = await asyncio.to_thread(run_strategy_eod, target_date, trigger="watchdog")
        if isinstance(run, dict) and run.get("status") == "succeeded":
            self._completed_in_memory.add(("strategy_eod", target_date))
        self._set_task_state("strategy_eod", "triggered", target_date=target_date)
        return {"status": "triggered", "target_date": target_date}

    async def _patrol_eod_post(self, now: datetime) -> dict[str, Any]:
        today = now.date().isoformat()
        if not eod.EOD_CHAIN_ENABLED:
            self._set_task_state("eod_post", "disabled", target_date=today)
            return {"status": "disabled", "target_date": today}

        if not (_is_trading_day(now.date()) and now >= _at_time(now, eod.EOD_POST_AT)):
            self._set_task_state("eod_post", "not_due", target_date=today)
            return {"status": "not_due", "target_date": today}

        if not await asyncio.to_thread(eod.has_today_daily_bar, today):
            self._set_task_state("eod_post", "no_today_daily_bar", target_date=today)
            return {"status": "no_today_daily_bar", "target_date": today}

        if ("eod_post", today) in self._completed_in_memory:
            self._set_task_state("eod_post", "already_done", target_date=today)
            return {"status": "already_done", "target_date": today}

        pending = await asyncio.to_thread(_pending_post_steps, today)
        if not pending:
            self._completed_in_memory.add(("eod_post", today))
            self._set_task_state("eod_post", "already_done", target_date=today)
            return {"status": "already_done", "target_date": today}

        if await asyncio.to_thread(_any_active_post_step, pending):
            self._set_task_state("eod_post", "already_active", target_date=today)
            return {"status": "already_active", "target_date": today}

        ok, reason = self._can_attempt("eod_post", today, now)
        if not ok:
            self._set_task_state("eod_post", reason or "cooldown", target_date=today)
            return {"status": reason, "target_date": today}

        self._record_attempt("eod_post", today, now)
        log.info("守护进程主动发起 eod_post: today=%s pending=%d", today, len(pending))
        await asyncio.to_thread(eod.run_post_chain, today, skip_succeeded_today=True)

        pg_up = await asyncio.to_thread(task_store.is_available)
        if not pg_up or not await asyncio.to_thread(_pending_post_steps, today):
            self._completed_in_memory.add(("eod_post", today))
        self._set_task_state(
            "eod_post", "triggered", target_date=today, detail=f"pending={len(pending)}"
        )
        return {"status": "triggered", "target_date": today, "pending": len(pending)}

    async def _patrol_news_fetch(self, now: datetime) -> dict[str, Any]:
        today = now.date().isoformat()
        if not news_task.NEWS_ENABLED:
            self._set_task_state("news_fetch", "disabled", target_date=today)
            return {"status": "disabled", "target_date": today}

        if now < _at_time(now, news_task.NEWS_FETCH_AT):
            self._set_task_state("news_fetch", "not_due", target_date=today)
            return {"status": "not_due", "target_date": today}

        already_done = (
            ("news_fetch", today) in self._completed_in_memory
            or await asyncio.to_thread(has_succeeded_for_date, "news_fetch", today)
        )
        if already_done:
            self._set_task_state("news_fetch", "already_done", target_date=today)
            return {"status": "already_done", "target_date": today}

        if await asyncio.to_thread(_has_active_run, "news_fetch"):
            self._set_task_state("news_fetch", "already_active", target_date=today)
            return {"status": "already_active", "target_date": today}

        ok, reason = self._can_attempt("news_fetch", today, now)
        if not ok:
            self._set_task_state("news_fetch", reason or "cooldown", target_date=today)
            return {"status": reason, "target_date": today}

        self._record_attempt("news_fetch", today, now)
        log.info("守护进程主动发起 news_fetch: today=%s", today)
        run = await asyncio.to_thread(run_news_fetch_guarded, today, trigger="watchdog")
        if isinstance(run, dict) and run.get("status") == "succeeded":
            self._completed_in_memory.add(("news_fetch", today))
        self._set_task_state("news_fetch", "triggered", target_date=today)
        return {"status": "triggered", "target_date": today}

    async def _patrol_meta_sync(self, now: datetime) -> dict[str, Any]:
        from .. import meta_sync
        from ..routers import stocks

        today = now.date().isoformat()
        if not WATCHDOG_META_SYNC_ENABLED:
            self._set_task_state("meta_sync", "disabled", target_date=today)
            return {"status": "disabled"}

        if stocks._SYNC_RUNNING:
            self._set_task_state("meta_sync", "already_active", target_date=today)
            return {"status": "already_active"}

        ok, reason = self._can_attempt("meta_sync", today, now)
        if not ok:
            self._set_task_state("meta_sync", reason or "cooldown", target_date=today)
            return {"status": reason}

        due = await asyncio.to_thread(meta_sync.due_domains)
        if not due:
            self._set_task_state("meta_sync", "up_to_date", target_date=today)
            return {"status": "up_to_date"}

        domains = [d for d in meta_sync.DOMAIN_ORDER if d in set(due)]
        if not domains:
            self._set_task_state("meta_sync", "up_to_date", target_date=today)
            return {"status": "up_to_date"}

        self._record_attempt("meta_sync", today, now)
        job_id = await asyncio.to_thread(stocks._begin_market_sync, domains, False)
        if job_id is None:
            self._set_task_state("meta_sync", "already_active", target_date=today)
            return {"status": "already_active"}

        log.info("守护进程主动发起 meta_sync: domains=%s job_id=%s", domains, job_id)
        asyncio.create_task(
            stocks._run_market_sync_task(domains, False, job_id),
            name="watchdog-meta-sync",
        )
        self._set_task_state(
            "meta_sync", "triggered", target_date=today, detail=",".join(domains)
        )
        return {"status": "triggered", "domains": domains, "job_id": job_id}

    def _daily_tasks_all_completed(
        self, today: str, app_module: Any
    ) -> tuple[bool, list[str]]:
        """检查当日全部已启用的定时任务是否均已完成且无活跃执行。"""
        from .. import incremental_engine
        from ..wecom.pushers import eod_bsp_digest

        pending: list[str] = []

        if eod.EOD_CHAIN_ENABLED:
            watermark = kl_reader.latest_daily_bar_date()
            kl_failed = _last_run_failed_for_date("kl_ingest", today)
            if watermark is None or watermark < today or kl_failed or _has_active_run("kl_ingest"):
                pending.append("kl_ingest")

        if bool(getattr(app_module, "BSP_CATCHUP_ENABLED", True)):
            ok_at = incremental_engine.get_last_eod_ok_at()
            bsp_done = (
                (ok_at is not None and ok_at.date().isoformat() == today)
                or ("bsp_eod", today) in self._completed_in_memory
                or has_succeeded_for_date("bsp_eod", today)
            )
            if not bsp_done or _has_active_run("bsp_eod"):
                pending.append("bsp_eod")

            if (
                eod_bsp_digest.EOD_BSP_PUSH_ENABLED
                and has_succeeded_for_date("kl_ingest_eod_rest", today)
            ):
                push_done = (
                    ("bsp_eod_push", today) in self._completed_in_memory
                    or has_succeeded_for_date("bsp_eod_push", today)
                )
                if not push_done or _has_active_run("bsp_eod_push"):
                    pending.append("bsp_eod_push")

        if bool(getattr(app_module, "STRATEGY_SCAN_ENABLED", True)):
            strat_done = (
                ("strategy_eod", today) in self._completed_in_memory
                or has_succeeded_for_date("strategy_eod", today)
            )
            if not strat_done or _has_active_run("strategy_eod"):
                pending.append("strategy_eod")

        if eod.EOD_CHAIN_ENABLED:
            if ("eod_post", today) not in self._completed_in_memory:
                pending_steps = _pending_post_steps(today)
                if pending_steps or _any_active_post_step([k for k, _ in eod.POST_STEPS]):
                    pending.append("eod_post")

        if news_task.NEWS_ENABLED:
            news_done = (
                ("news_fetch", today) in self._completed_in_memory
                or has_succeeded_for_date("news_fetch", today)
            )
            if not news_done or _has_active_run("news_fetch"):
                pending.append("news_fetch")

        return len(pending) == 0, pending

    async def _patrol_bsp_retention_prune(
        self, now: datetime, *, app_module: Any
    ) -> dict[str, Any]:
        today = now.date().isoformat()
        if not BSP_RETENTION_PRUNE_ENABLED:
            self._set_task_state("bsp_retention_prune", "disabled", target_date=today)
            return {"status": "disabled", "target_date": today}

        if not _is_trading_day(now.date()):
            self._set_task_state("bsp_retention_prune", "not_trading_day", target_date=today)
            return {"status": "not_trading_day", "target_date": today}

        already_done = (
            ("bsp_retention_prune", today) in self._completed_in_memory
            or await asyncio.to_thread(has_succeeded_for_date, "bsp_retention_prune", today)
        )
        if already_done:
            self._set_task_state("bsp_retention_prune", "already_done", target_date=today)
            return {"status": "already_done", "target_date": today}

        if await asyncio.to_thread(_has_active_run, "bsp_retention_prune"):
            self._set_task_state("bsp_retention_prune", "already_active", target_date=today)
            return {"status": "already_active", "target_date": today}

        all_done, pending = await asyncio.to_thread(
            self._daily_tasks_all_completed, today, app_module
        )
        if not all_done:
            self._set_task_state(
                "bsp_retention_prune",
                "waiting_tasks",
                target_date=today,
                detail=",".join(pending),
            )
            return {"status": "waiting_tasks", "target_date": today, "pending": pending}

        ok, reason = self._can_attempt("bsp_retention_prune", today, now)
        if not ok:
            self._set_task_state(
                "bsp_retention_prune", reason or "cooldown", target_date=today
            )
            return {"status": reason, "target_date": today}

        self._record_attempt("bsp_retention_prune", today, now)
        log.info("当日定时任务全部完成，触发 bsp_retention_prune: target_date=%s", today)
        run = await asyncio.to_thread(
            run_bsp_retention_prune, today, trigger="watchdog"
        )
        if isinstance(run, dict) and run.get("status") == "succeeded":
            self._completed_in_memory.add(("bsp_retention_prune", today))
        self._set_task_state("bsp_retention_prune", "triggered", target_date=today)
        return {"status": "triggered", "target_date": today}

    async def patrol(self, now: datetime | None = None) -> dict[str, Any]:
        """执行一轮完整巡检（协程保活 + 逾期任务主动补跑）。"""
        lock = self._ensure_patrol_lock()
        if lock.locked():
            return {"skipped": "already_patrolling"}

        from .. import app as app_module

        async with lock:
            current = now or datetime.now()
            loop_actions = await self._check_loops()
            tasks_summary: dict[str, Any] = {}

            kl_just_succeeded = False
            expected_date = expected_daily_bar_date(current, eod.KL_INGEST_AT)
            try:
                kl_res, kl_just_succeeded, expected_date = await self._patrol_kl_ingest(
                    current
                )
                tasks_summary["kl_ingest"] = kl_res
            except Exception as e:
                log.exception("守护进程巡检 kl_ingest 失败")
                self._set_task_state("kl_ingest", "error", detail=repr(e))
                tasks_summary["kl_ingest"] = {"status": "error", "error": repr(e)}

            for key, fn in (
                (
                    "bsp_eod",
                    lambda: self._patrol_bsp_eod(
                        current,
                        expected_date=expected_date,
                        kl_ingest_just_succeeded=kl_just_succeeded,
                        app_module=app_module,
                    ),
                ),
                (
                    "bsp_eod_push",
                    lambda: self._patrol_bsp_eod_push(current),
                ),
                (
                    "strategy_eod",
                    lambda: self._patrol_strategy_eod(
                        current,
                        expected_date=expected_date,
                        kl_ingest_just_succeeded=kl_just_succeeded,
                        app_module=app_module,
                    ),
                ),
                ("eod_post", lambda: self._patrol_eod_post(current)),
                ("news_fetch", lambda: self._patrol_news_fetch(current)),
                ("meta_sync", lambda: self._patrol_meta_sync(current)),
                (
                    "bsp_retention_prune",
                    lambda: self._patrol_bsp_retention_prune(current, app_module=app_module),
                ),
            ):
                try:
                    tasks_summary[key] = await fn()
                except Exception as e:
                    log.exception("守护进程巡检 %s 失败", key)
                    self._set_task_state(key, "error", detail=repr(e))
                    tasks_summary[key] = {"status": "error", "error": repr(e)}

            self._patrol_count += 1
            self._last_patrol_at = current.isoformat(timespec="seconds")
            return {
                "checked_at": self._last_patrol_at,
                "loops": loop_actions,
                "tasks": tasks_summary,
            }

    def trigger_patrol(self) -> dict[str, bool]:
        """异步触发一轮即时巡检；若已有巡检在跑则返回 already_running=True。"""
        lock = self._ensure_patrol_lock()
        if lock.locked() or any(not t.done() for t in self._manual_patrol_tasks):
            return {"triggered": False, "already_running": True}
        task = asyncio.create_task(self.patrol(), name="task-watchdog-manual-patrol")
        self._manual_patrol_tasks.add(task)
        task.add_done_callback(self._manual_patrol_tasks.discard)
        return {"triggered": True, "already_running": False}

    def get_status(self) -> dict[str, Any]:
        """返回守护进程只读运行状态快照。"""
        loops_out: dict[str, dict[str, Any]] = {}
        for name, stat in self._loop_stats.items():
            task = self._loop_tasks.get(name)
            running = bool(task is not None and not task.done())
            loops_out[name] = {
                "enabled": bool(stat.get("enabled")),
                "running": running,
                "restarts": int(stat.get("restarts", 0)),
                "consecutive_failures": int(stat.get("consecutive_failures", 0)),
                "last_started_at": stat.get("last_started_at"),
                "last_restart_at": stat.get("last_restart_at"),
                "last_exit_at": stat.get("last_exit_at"),
                "last_error": stat.get("last_error"),
            }
        patrolling = bool(
            (self._patrol_lock is not None and self._patrol_lock.locked())
            or any(not t.done() for t in self._manual_patrol_tasks)
        )
        return {
            "enabled": bool(WATCHDOG_ENABLED),
            "running": bool(self._running),
            "patrolling": patrolling,
            "startup_delay_seconds": WATCHDOG_STARTUP_DELAY_SECONDS,
            "interval_seconds": WATCHDOG_INTERVAL_SECONDS,
            "patrol_count": self._patrol_count,
            "last_patrol_at": self._last_patrol_at,
            "loops": loops_out,
            "tasks": {k: dict(v) for k, v in self._task_states.items()},
        }


watchdog = TaskWatchdog()
