# -*- coding: utf-8 -*-
"""
FastAPI 应用组装 — 挂载各 router，配置 CORS、中间件、内置到期检查调度。
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import meta_sync, system_store
from .alerts import alert_engine
from .routers import (
    agent,
    alerts,
    bsp,
    chan_config,
    data,
    monitor,
    news,
    notify,
    pattern,
    performance,
    portfolio,
    qa,
    review,
    screener,
    signals,
    stocks,
    strategy,
    system,
    tasks,
    watchlist,
    wecom,
)
from .screening import screener_store
from .signals import sync as signal_sync
from .tasks import task_manager
from .tasks.eod import _seconds_until
from .tasks.watchdog import watchdog

log = logging.getLogger("meta_sync_scheduler")
bsp_log = logging.getLogger("bsp_scheduler")
strategy_log = logging.getLogger("strategy_scheduler")
quote_log = logging.getLogger("alerts.scheduler")

# 到期检查间隔（秒）：默认 3600（小时级），可用环境变量覆盖（可测试性）
META_SYNC_INTERVAL_SECONDS = int(os.environ.get("META_SYNC_INTERVAL_SECONDS", "3600"))

# ---- 买卖点补算调度（bsp-page-change D2：启动 + 低频 tick + 日终，电平触发可漏发自愈）----
# BSP_CATCHUP_ENABLED=0 关闭调度入口（回滚手段：关调度即可，引擎只写 PG）
# BSP_CATCHUP_TICK_SECONDS 低频 tick 间隔（默认 3600）
# BSP_CATCHUP_BATCH 每次 tick 最多补算键数（默认 20，分批跑游标天然断点可续；首次
#   全市场接入用 CLI: PYTHONPATH=. python -m WebAPI.incremental_engine --catch-up --limit 0）
# BSP_EOD_AT 日终触发时刻 "HH:MM"（默认 16:30，收盘后；日终为主、盘中预留）
BSP_CATCHUP_ENABLED = os.environ.get("BSP_CATCHUP_ENABLED", "1") != "0"
BSP_CATCHUP_TICK_SECONDS = int(os.environ.get("BSP_CATCHUP_TICK_SECONDS", "3600"))
BSP_CATCHUP_BATCH = int(os.environ.get("BSP_CATCHUP_BATCH", "20"))
BSP_EOD_AT = os.environ.get("BSP_EOD_AT", "16:30")

# ---- 策略信号扫描调度（strategy-task-redesign design D4：EOD 复用 + 独立游标表）----
# STRATEGY_SCAN_ENABLED=0 关闭策略扫描（回滚手段：关调度即可）
# 日终只取 mode='persistent' 的任务做增量扫描；test 任务只在用户启动/续跑时执行
STRATEGY_SCAN_ENABLED = os.environ.get("STRATEGY_SCAN_ENABLED", "1") != "0"

# ---- 企微智能机器人长连接（wecom-integration design §6）----
# WECOM_ENABLED=0 关闭长连接（默认 1）；缺 WECOM_BOT_ID/SECRET 时 bot 自身记
# unconfigured，不影响其他服务。密钥只读环境变量，绝不落库/进日志。
WECOM_ENABLED = os.environ.get("WECOM_ENABLED", "1") != "0"
wecom_log = logging.getLogger("wecom.bot")


async def _meta_sync_scheduler(interval_seconds: Optional[int] = None) -> None:
    """内置到期检查协程（任务 4.3）。

    每 `META_SYNC_INTERVAL_SECONDS`（默认 1 小时）醒来一次；非 running 时调用
    due_domains() 做到期判定，有到期域即以 force=False 走与手动触发相同的后台执行
    路径（共用 _SYNC_RUNNING 防重入）；未到期时零网络请求。
    """
    interval = interval_seconds if interval_seconds is not None else META_SYNC_INTERVAL_SECONDS
    log.info("meta sync scheduler started, interval=%ss", interval)
    while True:
        await asyncio.sleep(interval)
        try:
            if stocks._SYNC_RUNNING:
                continue
            due = await asyncio.to_thread(meta_sync.due_domains)
            if not due:
                continue
            domains = [d for d in meta_sync.DOMAIN_ORDER if d in set(due)]
            log.info("due domains found: %s", domains)
            job_id = stocks._begin_market_sync(domains, force=False)
            if job_id is None:
                continue  # 手动任务刚好抢先 —— 共用防重入
            asyncio.create_task(stocks._run_market_sync_task(domains, False, job_id))
        except asyncio.CancelledError:
            log.info("meta sync scheduler cancelled")
            raise
        except Exception:  # 调度失败不影响服务
            log.exception("meta sync scheduler iteration failed")


async def _bsp_tick_loop() -> None:
    """低频 tick 水位补算（bsp-page-change 3.6：启动触发 + 定时触发）。

    启动即跑一批（电平触发：无论错过多少次调度，任何入口触发时自然补上），
    之后每 BSP_CATCHUP_TICK_SECONDS 醒来一批；每批最多 BSP_CATCHUP_BATCH 个键。
    """
    from .incremental_engine import catch_up

    first = True
    while True:
        if not first:
            await asyncio.sleep(BSP_CATCHUP_TICK_SECONDS)
        first = False
        try:
            result = await asyncio.to_thread(catch_up, None, None, None, BSP_CATCHUP_BATCH, False)
            if result["updated"] or result["failed"]:
                bsp_log.info(
                    "catch_up tick: scanned=%s updated=%s failed=%s",
                    result["scanned"], result["updated"], len(result["failed"]),
                )
        except asyncio.CancelledError:
            bsp_log.info("bsp tick loop cancelled")
            raise
        except Exception:
            bsp_log.exception("bsp catch_up tick failed")


async def _bsp_eod_loop() -> None:
    """日终流水线（bsp-page-change 3.7）：每日 BSP_EOD_AT 扫描当日有新增 K 线的股票补算。

    入口选择：服务内日终调度为主（与 _meta_sync_scheduler 同模式），CLI
    `python -m WebAPI.incremental_engine --eod` 为 cron 兜底，两入口共用同一实现。
    """
    from .tasks import watchdog as watchdog_mod

    while True:
        await asyncio.sleep(_seconds_until(BSP_EOD_AT))
        try:
            await asyncio.to_thread(watchdog_mod.run_bsp_eod, trigger="schedule")
        except asyncio.CancelledError:
            bsp_log.info("bsp eod loop cancelled")
            raise
        except Exception:
            bsp_log.exception("bsp eod pipeline failed")


def _run_strategy_eod() -> dict:
    """策略日终扫描（strategy-signal-page 任务 3.2 → strategy-task-redesign D4）：
    全部 persistent 任务增量扫描。

    run_eod_tasks 只取 mode='persistent' 的任务（test 任务不参与日终调度，
    只在用户启动/续跑时执行）；水位门不变（无新 K 线的 code 不重扫；
    幂等：唯一键 + ON CONFLICT ... WHERE frozen = FALSE）。返回汇总摘要
    {tasks, scanned, updated, failed}。
    """
    from .strategy_engines.scheduler import run_eod_tasks

    summaries = run_eod_tasks()
    scanned = sum(s.get("scanned", 0) for s in summaries)
    updated = sum(s.get("updated", 0) for s in summaries)
    failed = sum(len(s.get("failed", [])) for s in summaries)
    return {
        "tasks": len(summaries),
        "scanned": scanned,
        "updated": updated,
        "failed": failed,
    }


async def _strategy_eod_loop() -> None:
    """策略信号日终调度（strategy-task-redesign design D4）。

    在 _bsp_eod_loop 触发点之后顺序执行（同一 BSP_EOD_AT 时刻，策略阶段在
    bsp 阶段之后追加），独立 try/except、独立 logger——策略扫描失败互不影响
    bsp 日终流水线（设计 D4「失败互不影响」）。只扫 persistent 任务
    （test 任务不参与日终调度）。
    """
    from .tasks import watchdog as watchdog_mod

    while True:
        await asyncio.sleep(_seconds_until(BSP_EOD_AT))
        try:
            await asyncio.to_thread(watchdog_mod.run_strategy_eod, trigger="schedule")
        except asyncio.CancelledError:
            strategy_log.info("strategy eod loop cancelled")
            raise
        except Exception:
            strategy_log.exception("strategy eod scan failed")


async def _alert_quote_loop() -> None:
    """盘中行情规则调度（design §7）：交易时段内每 ALERT_QUOTE_SECONDS 评估一次。

    与信号同步循环同形：``asyncio.to_thread`` 执行阻塞 IO，单轮异常只记日志、
    不退出循环；非交易时段直接跳过（不读行情）。关停时由 lifespan 取消。
    """
    quote_log.info(
        "alert quote loop started, interval=%ss", alert_engine.ALERT_QUOTE_SECONDS
    )
    while True:
        await asyncio.sleep(alert_engine.ALERT_QUOTE_SECONDS)
        try:
            if not alert_engine.in_trading_hours():
                continue
            result = await asyncio.to_thread(alert_engine.run_quote_rules)
            if result.get("triggered"):
                quote_log.info(
                    "alert quote tick: evaluated=%s triggered=%s",
                    result.get("evaluated"),
                    len(result["triggered"]),
                )
        except asyncio.CancelledError:
            quote_log.info("alert quote loop cancelled")
            raise
        except Exception:
            quote_log.exception("alert quote tick failed")


async def _dev_outbox_loop() -> None:
    """代码任务结果 outbox 补发循环：等待企微长连接就绪后每 5 秒扫描。"""
    from .dev_agent import outbox as dev_outbox

    await asyncio.sleep(3)
    while True:
        try:
            await asyncio.to_thread(dev_outbox.flush_outbox_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("dev outbox flush failed")
        await asyncio.sleep(5)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    # 权限码种子：启动时补齐信号/预警/选股等新权限与默认角色授权（幂等）。
    # 失败只记日志，不阻断服务启动（PG 不可用时 ensure 自身也已降级返回）。
    try:
        await asyncio.to_thread(system_store.ensure_permission_seeds)
    except Exception:
        log.exception("权限种子初始化失败，服务继续启动")
    # 任务管理器（design D13）：清理遗留 running 行并启动队列消费协程；
    # 路由器通过 app.state.task_manager 也能取到同一实例。
    try:
        await task_manager.start()
    except Exception:
        log.exception("任务管理器启动失败，其余服务继续")
    app.state.task_manager = task_manager
    # 选股运行对齐：进程重启后 queued/running 行按其 task_run 终态收敛
    # （task_manager.start 已把遗留 running 任务标 failed）。
    try:
        reconciled = await asyncio.to_thread(
            screener_store.reconcile_stale_runs
        )
        if reconciled:
            log.info("已将 %d 条选股运行对齐到任务终态", reconciled)
    except Exception:
        log.exception("选股运行状态对齐失败，其余服务继续")

    # 注册并启动所有受管后台循环 + 任务守护进程（协程保活 + 逾期任务主动补跑）。
    eod_log = logging.getLogger("eod.chain")
    from .tasks import eod as eod_chain
    from .tasks import news as news_task

    watchdog.clear_loops()
    watchdog.register_loop(
        "meta_sync",
        lambda: _meta_sync_scheduler(),
        lambda: True,
    )
    watchdog.register_loop(
        "bsp_tick",
        lambda: _bsp_tick_loop(),
        lambda: BSP_CATCHUP_ENABLED,
    )
    watchdog.register_loop(
        "bsp_eod",
        lambda: _bsp_eod_loop(),
        lambda: BSP_CATCHUP_ENABLED,
    )
    if not BSP_CATCHUP_ENABLED:
        bsp_log.info("bsp catch-up scheduler disabled (BSP_CATCHUP_ENABLED=0)")
    watchdog.register_loop(
        "strategy_eod",
        lambda: _strategy_eod_loop(),
        lambda: STRATEGY_SCAN_ENABLED,
    )
    if not STRATEGY_SCAN_ENABLED:
        strategy_log.info("strategy scan scheduler disabled (STRATEGY_SCAN_ENABLED=0)")
    watchdog.register_loop(
        "signal_sync",
        lambda: signal_sync.sync_loop(),
        lambda: signal_sync.SIGNAL_SYNC_ENABLED,
    )
    if not signal_sync.SIGNAL_SYNC_ENABLED:
        log.info("signal sync scheduler disabled (SIGNAL_SYNC_ENABLED=0)")
    watchdog.register_loop(
        "alert_quote",
        lambda: _alert_quote_loop(),
        lambda: alert_engine.ALERT_QUOTE_ENABLED,
    )
    if not alert_engine.ALERT_QUOTE_ENABLED:
        quote_log.info("alert quote scheduler disabled (ALERT_QUOTE_ENABLED=0)")
    watchdog.register_loop(
        "dev_outbox",
        lambda: _dev_outbox_loop(),
        lambda: True,
    )
    watchdog.register_loop(
        "eod_chain",
        lambda: eod_chain.eod_loop(),
        lambda: eod_chain.EOD_CHAIN_ENABLED,
    )
    if not eod_chain.EOD_CHAIN_ENABLED:
        eod_log.info("日终链路未启用 (EOD_CHAIN_ENABLED=0)")
    watchdog.register_loop(
        "news_fetch",
        lambda: news_task.news_loop(),
        lambda: news_task.NEWS_ENABLED,
    )
    if not news_task.NEWS_ENABLED:
        log.info("新闻采集未启用 (NEWS_ENABLED=0)")

    from .chan_watch import scheduler as chan_watch_scheduler

    watchdog.register_loop(
        "chan_watch",
        lambda: chan_watch_scheduler.watch_loop(),
        lambda: chan_watch_scheduler.CHAN_WATCH_ENABLED,
    )

    # 代码任务恢复：清理遗留 running、补拉起待执行任务的 worker
    try:
        from .dev_agent import job_store as dev_job_store
        from .dev_agent import worker as dev_worker

        cleaned = await asyncio.to_thread(dev_job_store.mark_stale_running_failed, 10)
        if cleaned:
            log.info("已将 %d 条心跳超时的代码任务标为 failed", cleaned)
        if await asyncio.to_thread(dev_job_store.has_pending_jobs):
            await asyncio.to_thread(dev_worker.ensure_worker, None, os.getpid())
    except Exception:
        log.exception("代码任务启动恢复失败，其余服务继续")

    await watchdog.start()
    app.state.watchdog = watchdog

    # 企微长连接（wecom-integration design §6）：与调度 loop 同模式启动/停止；
    # bot.start() 只建后台任务，缺配置或未装 SDK 时自身降级为 unconfigured。
    bot = None
    if WECOM_ENABLED:
        try:
            from .wecom.bot import WeComBot

            bot = WeComBot()
            await bot.start()
        except Exception:
            wecom_log.exception("企微机器人启动失败，其余服务继续")
            bot = None
    else:
        wecom_log.info("企微长连接未启用 (WECOM_ENABLED=0)")
    # 管理接口通过 app.state.wecom_bot 读取同一个实例（禁用/启动失败时为 None），
    # 绝不二次构造 bot（否则同一 Bot 双实例会互踢连接）。
    app.state.wecom_bot = bot
    # 企微推送调度：与长连接共用总开关，但独立于 bot 自身的配置守卫
    # （缺 BOT_ID/SECRET 也要按 WECOM_GROUP_WEBHOOK 发群推送）。
    if WECOM_ENABLED:
        try:
            from .wecom import push_scheduler

            await push_scheduler.start()
        except Exception:
            wecom_log.exception("企微推送调度启动失败，其余服务继续")
    else:
        wecom_log.info("企微推送调度未启用 (WECOM_ENABLED=0)")
    try:
        yield
    finally:
        if WECOM_ENABLED:
            try:
                from .wecom import push_scheduler

                await push_scheduler.stop()
            except Exception:
                wecom_log.exception("企微推送调度停止失败")
        if bot is not None:
            try:
                await bot.stop()
            except Exception:
                wecom_log.exception("企微机器人停止失败")
        try:
            await watchdog.stop()
        except Exception:
            log.exception("任务守护进程停止失败")
        try:
            await task_manager.stop()
        except Exception:
            log.exception("任务管理器停止失败")


app = FastAPI(
    title="chan.py Web Viewer API",
    description="缠论技术分析 JSON API -- K 线 + 笔/线段/中枢/买卖点",
    version="0.1.0",
    lifespan=_lifespan,
)

# lifespan 未运行（如直接挂载/单测）时的安全默认；正式启动由 _lifespan 覆盖。
app.state.wecom_bot = None
app.state.task_manager = None
app.state.watchdog = None

# ---- CORS 中间件 ----
# 5174 = Vite 在 5173 被占时的自动换端口（本地开发便利）
# 私有网段正则：用局域网 IP / WSL / Docker 宿主地址（如 172.22.0.1）访问 dev server
# 时，浏览器 Origin 不是 localhost，Vite 代理会原样转发给后端；不放开会 400
# 「Disallowed CORS origin」（登录直接失败）。仅放行 http + 私有地址。
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ],
    allow_origin_regex=(
        r"^http://(localhost|127\.0\.0\.1|"
        r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
        r"172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|"
        r"192\.168\.\d{1,3}\.\d{1,3})(:\d{1,5})?$"
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---- 挂载业务路由 ----
app.include_router(stocks.router)
app.include_router(watchlist.router)
app.include_router(data.router)
app.include_router(bsp.router)
app.include_router(monitor.router)
app.include_router(news.router)
app.include_router(strategy.router)
app.include_router(performance.router)
app.include_router(portfolio.router)
app.include_router(review.router)
app.include_router(screener.router)
app.include_router(signals.router)
app.include_router(alerts.router)
app.include_router(notify.router)
app.include_router(tasks.router)
app.include_router(system.router)
app.include_router(qa.router)
app.include_router(chan_config.router)
app.include_router(pattern.router)
app.include_router(agent.router)
app.include_router(wecom.router)
