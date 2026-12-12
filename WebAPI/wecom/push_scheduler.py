# -*- coding: utf-8 -*-
"""
企微定时推送调度器（design §10.1）。

职责：
    - 交易日感知：``is_trading_day`` 走 ``IngestUtil.get_calendar()``；日历不可用时
      **失败开放**（工作日照常视为交易日），warning 每个进程只记一次。
    - 时点补发：服务重启跨过推送时点后，当日未成功且距时点 ≤60 分钟则补发
      （开盘速览 ≤15 分钟，开盘已过内容失真）；否则记 ``skipped: missed``。
    - 等日终：收盘速览 ``params.wait_for_eod`` 默认开启。到点后若自选日线水位
      未到今日或日终流水线当日未成功，返回 ``waiting``，由循环每 5 分钟重试；
      最晚等到「时点 + 2 小时」，超时照常发送（渲染器自带日终注记）。
    - 发送只成功一次：成功写 ``push_log(status='ok')``，循环重查时靠
      ``already_ok_today`` 跳过。

时间口径：全程使用本机本地时间（naive datetime），与 ``app.py::_seconds_until``
及 ``push_store`` 的 ``date.today()`` 一致；不引入时区换算。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from datetime import date, datetime, timedelta
from typing import Optional

from .push_store import already_ok_today, append_log, list_tasks, mark_task_run
from .pushers import RENDERERS
from .pushers.webhook import send_markdown
from ..notify import route_store

log = logging.getLogger("wecom.push")

# 补发窗口（分钟）：普通任务 60，开盘速览 15
CATCH_UP_MINUTES = 60
MARKET_OPEN_CATCH_UP_MINUTES = 15
# 等日终：重试间隔与截止（时点 + 2 小时）
EOD_RETRY_SECONDS = 300
EOD_WAIT_DEADLINE = timedelta(hours=2)
# 自选抽样只读前 N 只，避免收盘时逐只查 DuckDB 过慢
WATCHLIST_SAMPLE = 10

# ---- 交易日历（进程内缓存；失败开放） ----

_CAL_LOADED = False
_CAL = None
_CAL_WARNED = False


def _default_calendar():
    """默认日历加载器（测试可替换模块级 ``get_calendar``）。"""
    from ChanAnalyse.DataAPI.IngestUtil import get_calendar

    return get_calendar()


# 模块级可替换：测试直接 patch push_scheduler.get_calendar
get_calendar = _default_calendar


def _calendar():
    """取交易日历（进程内缓存；None 亦缓存，避免每次调用都 import/告警）。"""
    global _CAL_LOADED, _CAL
    if not _CAL_LOADED:
        _CAL = get_calendar()
        _CAL_LOADED = True
    return _CAL


def is_trading_day(d: date) -> bool:
    """是否交易日；日历不可用或日期超出覆盖范围时失败开放（工作日 True）。

    只有「日历可用且日期在覆盖范围内」才采信 ``is_session`` 的结果；
    超出覆盖上限（如麦蕊日历只到 2026-12-31、今天已是 2027）时按工作日兜底，
    避免把「未知的未来」当成「确定的非交易日」而永久压制推送。
    """
    global _CAL_WARNED
    cal = _calendar()
    if cal is None:
        if not _CAL_WARNED:
            log.warning("交易日历不可用，按工作日全开处理（失败开放）")
            _CAL_WARNED = True
        return d.weekday() < 5

    last = getattr(cal, "last_session", None)
    if last is not None:
        try:
            last_date = last.date() if hasattr(last, "date") else last
        except Exception:  # pragma: no cover - 非预期日历实现
            last_date = None
        if last_date is not None and d > last_date:
            if not _CAL_WARNED:
                log.warning(
                    "交易日历仅覆盖到 %s，%s 及之后按工作日全开处理（失败开放）",
                    last_date,
                    d,
                )
                _CAL_WARNED = True
            return d.weekday() < 5

    try:
        return bool(cal.is_session(d.isoformat()))
    except Exception as e:
        if not _CAL_WARNED:
            log.warning("交易日历判定失败（%s），按工作日全开处理（失败开放）", e)
            _CAL_WARNED = True
        return d.weekday() < 5


# ---- 时间工具 ----

def _parse_hhmm(hhmm: str) -> tuple[int, int]:
    """解析 "HH:MM"；非法时回退 16:30（与 _seconds_until 的兜底一致）。"""
    try:
        hour, minute = (int(x) for x in str(hhmm).split(":"))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(hhmm)
        return hour, minute
    except (TypeError, ValueError):
        log.warning("推送任务时间 %r 非法，回退 16:30", hhmm)
        return 16, 30


def _seconds_until(hhmm: str) -> float:
    """距下一次 hh:mm（本地时间）的秒数。

    与 ``WebAPI/app.py::_seconds_until`` 行为一致（app.py 不能反向 import
    本模块，故复制这一小段）：
        - 非法时间回退 16:30；
        - 今天时点已过 → 取明天同一时点。
    """
    now = datetime.now()
    hour, minute = _parse_hhmm(hhmm)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


# ---- 日终水位 ----

def _ts_to_date(value: Optional[int]) -> Optional[date]:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value) / 1000).date()
    except (TypeError, ValueError, OSError):
        return None


def _stock_last_bar_date(code: str) -> Optional[date]:
    """个股最新日线日期；优先 chan_service，回退 DuckDB（复用渲染器实现）。"""
    try:
        from .pushers.market_close import _kline_last_timestamp

        return _ts_to_date(_kline_last_timestamp(code, "K_DAY"))
    except Exception as e:  # 单只失败不阻塞水位判定
        log.warning("读取个股日线水位失败 %s: %s", code, e)
        return None


def _duckdb_max_bar_date() -> Optional[date]:
    """DuckDB 全库最新日线日期（无自选时的水位）。"""
    try:
        import duckdb

        from ..config import DUCKDB_PATH

        if not DUCKDB_PATH or not os.path.exists(DUCKDB_PATH):
            return None
        conn = duckdb.connect(DUCKDB_PATH, read_only=True)
        try:
            row = conn.execute(
                """SELECT MAX(time_key) FROM kline
                   WHERE kl_type = 'K_DAY' AND autype = 'QFQ'"""
            ).fetchone()
        finally:
            conn.close()
        if not row or row[0] is None:
            return None
        value = row[0]
        if hasattr(value, "date"):
            return value.date()
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").date()
    except Exception as e:
        log.warning("读取 DuckDB 日线水位失败: %s", e)
        return None


def _latest_kline_date(today: date) -> Optional[date]:
    """已入库的日线水位日期（用于等待日终）。

    市场级聚合：有自选时抽样前 N 只，取各自最新日线日期中的**最新**值——
    任一抽样个股今日已有 K 线即说明当日行情已入库（停牌股/个别滞后股不会
    把整个收盘推送拖到截止时间）；无自选取 DuckDB 全库最新日线。
    取不到：None = 未知，失败开放（不等待，照常发送并带渲染器注记）。
    """
    try:
        from .pushers.common import collect_watchlist

        watchlist = collect_watchlist() or []
    except Exception as e:
        log.warning("读取自选失败，改用全库日线水位: %s", e)
        watchlist = []

    codes = [s.get("code") for s in watchlist[:WATCHLIST_SAMPLE] if s.get("code")]
    if codes:
        dates = [d for d in (_stock_last_bar_date(c) for c in codes) if d is not None]
        if not dates:
            return None
        return max(dates)
    return _duckdb_max_bar_date()


def _eod_pending(today: date) -> bool:
    """日终是否仍未完成。

    主判据是内存标记 ``get_last_eod_ok_at()``（EOD 流水线当日已成功 → 不再等）；
    标记缺失（如刚重启）时才用市场级 K 线水位兜底：任一抽样个股今日已有日线
    即视为当日数据已入库。水位不可读视为未知（失败开放，不等待）。
    """
    try:
        from .. import incremental_engine

        ok_at = incremental_engine.get_last_eod_ok_at()
    except Exception as e:
        log.warning("读取日终完成时间失败（按未完成处理）: %s", e)
        ok_at = None
    if ok_at is not None and ok_at.date() == today:
        return False
    watermark = _latest_kline_date(today)
    return watermark is not None and watermark < today


# ---- 日志与发送 ----

def _write_push_log(
    task: dict,
    day: date,
    content: Optional[str],
    status: str,
    detail: Optional[str],
) -> None:
    """写 push_log，并同步记一条统一投递台账（两者失败都只告警）。"""
    task_id = task.get("id")
    if task_id is None:
        return
    try:
        append_log(task_id, day, content, status, detail)
    except Exception as e:
        log.warning("写推送日志失败 task=%s status=%s: %s", task.get("key"), status, e)
    # 定时摘要也进通知中心投递记录（design D4）：台账失败绝不能影响推送本身。
    try:
        route_store.record_delivery(
            event_type="push." + str(task.get("key") or ""),
            task_id=task_id,
            channel=str(task.get("target") or ""),
            target="",
            status=status,
            error=detail or None,
        )
    except Exception as e:
        log.warning(
            "写投递台账失败 task=%s status=%s: %s",
            task.get("key"),
            status,
            type(e).__name__,
        )


def _skip(task: dict, day: date, reason: str) -> dict[str, str]:
    log.info("push task %s -> skipped (%s)", task.get("key"), reason)
    _write_push_log(task, day, None, "skipped", reason)
    return {"status": "skipped", "detail": reason}


def _mark_task_run_safe(task: dict, status: str) -> None:
    """更新 push_task.last_run_at/last_status；失败只告警（不影响发送结果）。"""
    task_id = task.get("id")
    if task_id is None:
        return
    try:
        mark_task_run(task_id, status)
    except Exception as e:
        log.warning("更新任务运行状态失败 task=%s status=%s: %s", task_id, status, e)


def _sent_today_safe(task_id: int, day: date) -> bool:
    """查当日是否已成功；DB 故障按「未发」处理（失败开放，不丢当日推送）。"""
    try:
        return bool(already_ok_today(task_id, day))
    except Exception as e:
        log.warning("查询当日推送状态失败（按未发处理）task=%s: %s", task_id, e)
        return False


# 同一任务并发保护：reload 取消旧循环时，旧循环的 to_thread 可能仍在发送；
# 非阻塞锁保证同一任务不会同时发两次。手动执行撞上在途发送时返回 skipped。
_INFLIGHT: set[str] = set()
_INFLIGHT_LOCK = threading.Lock()


def _inflight_key(task: dict) -> str:
    task_id = task.get("id")
    return str(task_id) if task_id is not None else "key:%s" % task.get("key")


def execute_task(
    task: dict, now: Optional[datetime] = None, detail: Optional[str] = None
) -> dict[str, str]:
    """渲染 → 发送 → 落库；全程不抛出（循环与管理接口直接调用）。

    返回 ``{"status": "sent"|"skipped"|"error", "detail": str}``；``sent`` 对应
    push_log 的 ``ok``。``detail`` 参数用于管理接口手动执行时标 ``manual``。
    """
    task = task or {}
    day = (now or datetime.now()).date()
    key = task.get("key") or ""
    task_id = task.get("id")
    inflight = _inflight_key(task)
    with _INFLIGHT_LOCK:
        if inflight in _INFLIGHT:
            log.info("push task %s -> skipped (already_running)", key)
            return {"status": "skipped", "detail": "already_running"}
        _INFLIGHT.add(inflight)
    final_status = "error"  # push_log 口径：ok / skipped / error
    try:
        renderer = RENDERERS.get(key)
        if renderer is None:
            reason = "unknown renderer: %s" % key
            log.error("push task %s -> error (%s)", key, reason)
            _write_push_log(task, day, None, "error", reason)
            return {"status": "error", "detail": reason}

        try:
            content, skip_reason = renderer(task.get("params") or {}, day)
        except Exception as e:
            reason = "render failed: %s" % e
            log.exception("push task %s -> error (render failed)", key)
            _write_push_log(task, day, None, "error", reason)
            return {"status": "error", "detail": reason}

        if skip_reason or not content:
            final_status = "skipped"
            reason = skip_reason or "empty content"
            log.info("push task %s -> skipped (%s)", key, reason)
            _write_push_log(task, day, None, "skipped", reason)
            return {"status": "skipped", "detail": reason}

        # 发送前二次复核：渲染期间/手动执行/另一进程可能已成功；命中则不再发。
        # 唯一索引是最终兜底，这里避免多余的 HTTP 发送。
        if task_id is not None and _sent_today_safe(task_id, day):
            final_status = "skipped"
            log.info("push task %s -> skipped (already_sent, pre-send check)", key)
            _write_push_log(task, day, None, "skipped", "already_sent")
            return {"status": "skipped", "detail": "already_sent"}

        webhook_url = os.environ.get("WECOM_GROUP_WEBHOOK", "")
        if not webhook_url:
            # design §10.3：未配置 webhook 属于 skipped，不是错误。
            final_status = "skipped"
            reason = "webhook not configured"
            log.info("push task %s -> skipped (%s)", key, reason)
            _write_push_log(task, day, None, "skipped", reason)
            return {"status": "skipped", "detail": reason}

        try:
            result = send_markdown(webhook_url, content)
        except Exception as e:  # send_markdown 契约不抛，这里兜底
            result = {"ok": False, "detail": "send raised: %s" % e}
        if not result.get("ok"):
            reason = str(result.get("detail") or "send failed")
            if reason == "webhook not configured":
                final_status = "skipped"
                log.info("push task %s -> skipped (%s)", key, reason)
                _write_push_log(task, day, None, "skipped", reason)
                return {"status": "skipped", "detail": reason}
            log.warning("push task %s -> error (%s)", key, reason)
            _write_push_log(task, day, content, "error", reason)
            return {"status": "error", "detail": reason}

        final_status = "ok"
        log.info("push task %s -> sent", key)
        _write_push_log(task, day, content, "ok", detail or "ok")
        return {"status": "sent", "detail": detail or "ok"}
    except Exception as e:  # 最终兜底：日志失败等意外也不能打断循环
        log.exception("push task %s -> error (unexpected)", key)
        _write_push_log(task, day, None, "error", "unexpected: %s" % e)
        return {"status": "error", "detail": "unexpected: %s" % e}
    finally:
        _mark_task_run_safe(task, final_status)
        with _INFLIGHT_LOCK:
            _INFLIGHT.discard(inflight)


# ---- 决策入口 ----

# 本进程内「已在等日终」的任务（key -> 目标任务时点）。等日终期间不受 60 分钟
# 补发窗口限制，只由「时点 + 2 小时」截止兜底；重启后状态清空 → 仍按窗口判定。
_WAITING: dict[str, datetime] = {}


def run_due_task(task: dict, now: datetime) -> dict[str, str]:
    """判定并执行一次任务（注入 now 便于测试；不启动循环、不 sleep）。

    顺序：非交易日 → 当日已 ok → 时点未到 → 补发窗口 → 等日终 → 执行。
    ``not_due`` 不写 push_log（进程每次启动都会命中，写库只会刷噪声）；
    其余 skipped 均落库，便于后台查看「为什么没发」。
    """
    task = task or {}
    key = task.get("key") or ""
    today = now.date()
    wait_key = _inflight_key(task)

    if task.get("trading_day_only", True) and not is_trading_day(today):
        _WAITING.pop(wait_key, None)
        return _skip(task, today, "non_trading_day")

    task_id = task.get("id")
    if task_id is not None and _sent_today_safe(task_id, today):
        _WAITING.pop(wait_key, None)
        return _skip(task, today, "already_sent")

    hour, minute = _parse_hhmm(task.get("time"))
    task_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now < task_dt:
        log.info("push task %s -> skipped (not_due)", key)
        return {"status": "skipped", "detail": "not_due"}

    params = task.get("params") or {}
    wait_eod = key == "market_close" and bool(params.get("wait_for_eod", True))
    already_waiting = _WAITING.get(wait_key) == task_dt

    # 已在等日终的任务不受补发窗口约束（否则 18:00 后会被误判 missed，
    # 永远等不到 +2 小时的截止发送）。
    elapsed_min = (now - task_dt).total_seconds() / 60.0
    window = (
        MARKET_OPEN_CATCH_UP_MINUTES if key == "market_open" else CATCH_UP_MINUTES
    )
    if not already_waiting and elapsed_min > window:
        _WAITING.pop(wait_key, None)
        return _skip(task, today, "missed")

    if wait_eod:
        deadline = task_dt + EOD_WAIT_DEADLINE
        if now < deadline and _eod_pending(today):
            _WAITING[wait_key] = task_dt
            log.info("push task %s -> waiting (eod_pending)", key)
            return {"status": "waiting", "detail": "eod_pending"}

    _WAITING.pop(wait_key, None)
    return execute_task(task, now=now)


# ---- 调度循环 ----

# 任务标识 -> asyncio.Task（reload 时整体取消重建）
_loops: dict[object, asyncio.Task] = {}


def _in_catch_up_window(task: dict, now: datetime) -> bool:
    """now 是否落在任务当日补发窗口内（含边界）。"""
    hour, minute = _parse_hhmm(task.get("time"))
    task_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now < task_dt:
        return False
    window = (
        MARKET_OPEN_CATCH_UP_MINUTES if task.get("key") == "market_open" else CATCH_UP_MINUTES
    )
    return (now - task_dt).total_seconds() / 60.0 <= window


def _retry_delay_seconds(task: dict, now: datetime) -> float:
    """循环异常后的重试间隔。

    仍在补发窗口内 → 5 分钟后重试（瞬时 DB/网络错误不至于丢掉当日推送）；
    窗口已过 → 睡到下一时点。
    """
    if _in_catch_up_window(task, now):
        return EOD_RETRY_SECONDS
    return _seconds_until(task.get("time") or "")


async def _task_loop(task: dict) -> None:
    """单任务循环：启动即判定一次（覆盖重启跨时点补发），之后按时点等待。

    waiting（等日终）每 5 分钟重查；运行结果为 error（发送/渲染等瞬时失败）
    且仍在补发窗口内时同样每 5 分钟重试，避免一次网络抖动就丢掉当日推送；
    其余结果落定后睡到下一次时点（今天未到则今天，已过则明天）。
    """
    key = task.get("key") or str(task.get("id"))
    delay = 0.0
    while True:
        await asyncio.sleep(delay)
        try:
            while True:
                result = await asyncio.to_thread(run_due_task, task, datetime.now())
                status = result.get("status")
                if status == "waiting":
                    await asyncio.sleep(EOD_RETRY_SECONDS)
                    continue
                # 瞬时失败：仅当仍在补发窗口内才重试；窗口外睡到下一时点。
                if status == "error" and _in_catch_up_window(task, datetime.now()):
                    log.info("push task %s -> retry in %ss (error)", key, EOD_RETRY_SECONDS)
                    await asyncio.sleep(EOD_RETRY_SECONDS)
                    continue
                break
        except asyncio.CancelledError:
            log.info("push task loop cancelled: %s", key)
            raise
        except Exception:
            log.exception("push task loop failed: %s", key)
            delay = _retry_delay_seconds(task, datetime.now())
            continue
        delay = _seconds_until(task.get("time") or "")


async def stop() -> None:
    """取消并等待全部任务循环（含 reload 重试任务）；清空等日终状态。"""
    global _reload_retry
    retry = _reload_retry
    _reload_retry = None
    if retry is not None and retry is not asyncio.current_task() and not retry.done():
        retry.cancel()
        try:
            await retry
        except asyncio.CancelledError:
            pass
    loops = list(_loops.values())
    _loops.clear()
    for task in loops:
        task.cancel()
    for task in loops:
        try:
            await task
        except asyncio.CancelledError:
            pass
    _WAITING.clear()
    log.info("push scheduler stopped")


def _start_loops(tasks: list) -> None:
    """按任务表建立循环（需在事件循环内调用）。"""
    for task in tasks:
        if not task.get("enabled"):
            continue
        task_id = task.get("id")
        loop = asyncio.create_task(_task_loop(task), name="push-task-%s" % task_id)
        # 正常情况下任务总有 id；缺失时退回唯一键，保证 stop() 能取消到。
        _loops[task_id if task_id is not None else task.get("key") or id(task)] = loop


# reload 读任务表失败时的后台重试（PG 启动稍晚也不至于永久不调度）
RELOAD_RETRY_SECONDS = 300
_reload_retry: Optional[asyncio.Task] = None


async def _reload_retry_loop() -> None:
    global _reload_retry
    while True:
        await asyncio.sleep(RELOAD_RETRY_SECONDS)
        try:
            tasks = await asyncio.to_thread(list_tasks)
        except Exception as e:
            log.warning(
                "读取推送任务失败，%s 秒后重试: %s", RELOAD_RETRY_SECONDS, e
            )
            continue
        await stop()  # 当前任务在 stop 内被跳过取消
        _start_loops(tasks)
        _reload_retry = None
        log.info("push scheduler started: %d task(s)", len(_loops))
        return


def _ensure_reload_retry() -> None:
    global _reload_retry
    if _reload_retry is not None and not _reload_retry.done():
        return
    _reload_retry = asyncio.create_task(
        _reload_retry_loop(), name="push-reload-retry"
    )


async def reload() -> None:
    """取消旧循环并按最新任务表重建（后台改时间/开关后调用）。

    读表失败不永久放弃：起一个后台重试任务，每 5 分钟再试。
    """
    await stop()
    try:
        tasks = await asyncio.to_thread(list_tasks)
    except Exception:
        log.exception("读取推送任务失败，将每 %s 秒重试", RELOAD_RETRY_SECONDS)
        _ensure_reload_retry()
        return
    _start_loops(tasks)
    log.info("push scheduler started: %d task(s)", len(_loops))


async def start() -> None:
    """启动调度（幂等：重复调用等价于 reload）。"""
    await reload()
