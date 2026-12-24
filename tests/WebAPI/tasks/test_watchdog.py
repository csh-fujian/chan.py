"""任务守护进程契约：期望日期、逾期补跑链路、防重入/冷却/上限、断点续跑与循环保活。

全套离线单测：不触网、不连 PG、不起真实子进程、不碰默认 DuckDB。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pandas as pd

from WebAPI import app as app_module
from WebAPI import incremental_engine, meta_sync
from WebAPI.routers import stocks
from WebAPI.tasks import eod, news as news_task, watchdog as wd_mod


# ---------------------------------------------------------------- 假交易日历与工具


class _FakeCalendar:
    """只覆写 is_session / previous_session / last_session 的最小交易日历。"""

    def __init__(self, sessions: list[str]) -> None:
        self.sessions = pd.DatetimeIndex([pd.Timestamp(s) for s in sessions])
        self._set = set(sessions)
        self.last_session = self.sessions[-1]

    def is_session(self, day_str: str) -> bool:
        return str(day_str)[:10] in self._set

    def previous_session(self, ts: pd.Timestamp) -> pd.Timestamp:
        d_str = ts.strftime("%Y-%m-%d")
        prev = [s for s in sorted(self._set) if s < d_str]
        if not prev:
            raise ValueError(f"no session before {d_str}")
        return pd.Timestamp(prev[-1])

    def date_to_session(self, ts: pd.Timestamp, direction: str = "previous") -> pd.Timestamp:
        d_str = ts.strftime("%Y-%m-%d")
        prev = [s for s in sorted(self._set) if s <= d_str]
        if not prev:
            raise ValueError(f"no session <= {d_str}")
        return pd.Timestamp(prev[-1])


def _install_clean_env(
    monkeypatch,
    *,
    watermark: str | None = "2026-12-14",
    runs_by_kind: dict[str, list[dict]] | None = None,
    sessions: list[str] | None = None,
):
    """隔离所有外部依赖，返回新构造的 TaskWatchdog 实例与记录字典。"""
    sessions = sessions or ["2026-12-11", "2026-12-14", "2026-12-15"]
    cal = _FakeCalendar(sessions)
    monkeypatch.setattr(wd_mod.IngestUtil, "get_calendar", lambda: cal)

    state = {"watermark": watermark, "eod_ok_at": None}
    runs = runs_by_kind if runs_by_kind is not None else {}

    monkeypatch.setattr(
        wd_mod.kl_reader, "latest_daily_bar_date", lambda: state["watermark"]
    )
    monkeypatch.setattr(
        eod, "has_today_daily_bar", lambda today: state["watermark"] == today
    )
    monkeypatch.setattr(
        wd_mod.task_store,
        "list_runs",
        lambda kind="", status="", limit=50: [
            r
            for r in runs.get(kind, [])
            if not status or r.get("status") == status
        ][:limit],
    )
    monkeypatch.setattr(wd_mod.task_store, "is_available", lambda: True)
    monkeypatch.setattr(
        incremental_engine, "get_last_eod_ok_at", lambda: state["eod_ok_at"]
    )
    monkeypatch.setattr(
        incremental_engine,
        "mark_eod_ok",
        lambda dt=None: state.__setitem__("eod_ok_at", dt or datetime(2026, 12, 15, 20, 10)),
    )

    # 默认关闭所有真实动作，按用例覆写
    monkeypatch.setattr(eod, "EOD_CHAIN_ENABLED", True)
    monkeypatch.setattr(eod, "KL_INGEST_AT", "15:35")
    monkeypatch.setattr(eod, "EOD_POST_AT", "17:00")
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(app_module, "BSP_CATCHUP_ENABLED", True)
    monkeypatch.setattr(app_module, "BSP_EOD_AT", "16:30")
    monkeypatch.setattr(app_module, "STRATEGY_SCAN_ENABLED", True)
    monkeypatch.setattr(news_task, "NEWS_ENABLED", True)
    monkeypatch.setattr(news_task, "NEWS_FETCH_AT", "18:10")
    monkeypatch.setattr(wd_mod, "WATCHDOG_META_SYNC_ENABLED", True)
    monkeypatch.setattr(wd_mod, "BSP_RETENTION_PRUNE_ENABLED", True)
    monkeypatch.setattr(wd_mod, "WATCHDOG_RETRY_COOLDOWN_SECONDS", 1800.0)
    monkeypatch.setattr(wd_mod, "WATCHDOG_MAX_RETRIES_PER_DAY", 3)
    monkeypatch.setattr(stocks, "_SYNC_RUNNING", False)
    monkeypatch.setattr(meta_sync, "due_domains", lambda: [])
    monkeypatch.setattr(
        wd_mod,
        "run_bsp_retention_prune",
        lambda target_date=None, *, trigger="watchdog": {
            "id": 900,
            "kind": "bsp_retention_prune",
            "status": "succeeded",
            "params": {"target_date": target_date, "trigger": trigger},
        },
    )

    return wd_mod.TaskWatchdog(), state, runs


# ---------------------------------------------------------------- 期望交易日判定


def test_expected_daily_bar_date_before_and_after_ingest_time(monkeypatch):
    cal = _FakeCalendar(["2026-12-11", "2026-12-14", "2026-12-15"])
    monkeypatch.setattr(wd_mod.IngestUtil, "get_calendar", lambda: cal)
    monkeypatch.setattr(eod, "KL_INGEST_AT", "15:35")

    # 15:32 介于 15:00+lag(30m) 与 KL_INGEST_AT(15:35) 之间：仍取上一交易日，不抢跑
    assert wd_mod.expected_daily_bar_date(datetime(2026, 12, 15, 15, 32)) == "2026-12-14"
    # 盘中 11:00：取上一交易日
    assert wd_mod.expected_daily_bar_date(datetime(2026, 12, 15, 11, 0)) == "2026-12-14"
    # 15:35 之后（含 20:09）：取当日
    assert wd_mod.expected_daily_bar_date(datetime(2026, 12, 15, 20, 9)) == "2026-12-15"


def test_expected_daily_bar_date_weekend_and_calendar_fallback(monkeypatch):
    cal = _FakeCalendar(["2026-12-11"])
    monkeypatch.setattr(wd_mod.IngestUtil, "get_calendar", lambda: cal)
    # 周六 -> 周五
    assert wd_mod.expected_daily_bar_date(datetime(2026, 12, 12, 10, 0)) == "2026-12-11"

    # 日历不可用时按工作日兜底
    monkeypatch.setattr(wd_mod.IngestUtil, "get_calendar", lambda: None)
    assert wd_mod.expected_daily_bar_date(datetime(2026, 12, 15, 10, 0), "15:35") == "2026-12-14"
    assert wd_mod.expected_daily_bar_date(datetime(2026, 12, 15, 16, 0), "15:35") == "2026-12-15"
    assert wd_mod.expected_daily_bar_date(datetime(2026, 12, 13, 10, 0), "15:35") == "2026-12-11"


# ---------------------------------------------------------------- 逾期补跑核心链路


def test_patrol_catches_up_full_chain_in_order_and_is_idempotent(monkeypatch):
    wd, state, runs = _install_clean_env(monkeypatch, watermark="2026-12-14")
    events: list[str] = []

    async def fake_ingest(params=None):
        events.append("kl_ingest")
        state["watermark"] = "2026-12-15"
        runs.setdefault("kl_ingest", []).insert(
            0, {"id": 1, "kind": "kl_ingest", "status": "succeeded", "params": params or {}}
        )
        return True

    def fake_bsp_eod(day=None, *, trigger="watchdog"):
        events.append(f"bsp_eod:{day}:{trigger}")
        runs.setdefault("bsp_eod", []).insert(
            0, {"id": 2, "kind": "bsp_eod", "status": "succeeded", "params": {"target_date": day}}
        )
        return {"id": 2, "kind": "bsp_eod", "status": "succeeded"}

    def fake_strategy_eod(target_date=None, *, trigger="watchdog"):
        events.append(f"strategy_eod:{target_date}:{trigger}")
        runs.setdefault("strategy_eod", []).insert(
            0, {"id": 3, "kind": "strategy_eod", "status": "succeeded", "params": {"target_date": target_date}}
        )
        return {"id": 3, "kind": "strategy_eod", "status": "succeeded"}

    def fake_post_chain(today, *, skip_succeeded_today=False):
        events.append(f"eod_post:{today}:skip={skip_succeeded_today}")
        for idx, (kind, _) in enumerate(eod.POST_STEPS, start=10):
            runs.setdefault(kind, []).insert(
                0, {"id": idx, "kind": kind, "status": "succeeded", "params": {"target_date": today}}
            )

    def fake_news(target_date=None, *, trigger="watchdog"):
        events.append(f"news_fetch:{target_date}:{trigger}")
        runs.setdefault("news_fetch", []).insert(
            0, {"id": 99, "kind": "news_fetch", "status": "succeeded", "params": {"target_date": target_date}}
        )
        return {"id": 99, "kind": "news_fetch", "status": "succeeded"}

    monkeypatch.setattr(eod, "_run_scheduled_ingest", fake_ingest)
    monkeypatch.setattr(wd_mod, "run_bsp_eod", fake_bsp_eod)
    monkeypatch.setattr(wd_mod, "run_strategy_eod", fake_strategy_eod)
    monkeypatch.setattr(eod, "run_post_chain", fake_post_chain)
    monkeypatch.setattr(wd_mod, "run_news_fetch_guarded", fake_news)

    monkeypatch.setattr(meta_sync, "due_domains", lambda: ["profile", "identity"])
    monkeypatch.setattr(stocks, "_begin_market_sync", lambda domains, force: 77)

    async def fake_market_sync_task(domains, force, job_id):
        events.append(f"meta_sync:{','.join(domains)}:{job_id}")

    monkeypatch.setattr(stocks, "_run_market_sync_task", fake_market_sync_task)

    now = datetime(2026, 12, 15, 20, 9, 0)

    async def run_scenario():
        first = await wd.patrol(now=now)
        await asyncio.sleep(0)  # 让异步启动的 meta_sync task 完成
        second = await wd.patrol(now=now + timedelta(minutes=5))
        return first, second

    first, second = asyncio.run(run_scenario())

    assert events == [
        "kl_ingest",
        "bsp_eod:2026-12-15:watchdog",
        "strategy_eod:2026-12-15:watchdog",
        "eod_post:2026-12-15:skip=True",
        "news_fetch:2026-12-15:watchdog",
        "meta_sync:identity,profile:77",
    ]
    assert first["tasks"]["kl_ingest"]["status"] == "triggered"
    assert first["tasks"]["bsp_eod"]["status"] == "triggered"
    assert first["tasks"]["strategy_eod"]["status"] == "triggered"
    assert first["tasks"]["eod_post"]["status"] == "triggered"
    assert first["tasks"]["news_fetch"]["status"] == "triggered"
    assert first["tasks"]["meta_sync"]["status"] == "triggered"

    # 第二次巡检全量跳过（meta_sync 在冷却内也不再重复查）
    assert second["tasks"]["kl_ingest"]["status"] == "up_to_date"
    assert second["tasks"]["bsp_eod"]["status"] == "already_done"
    assert second["tasks"]["strategy_eod"]["status"] == "already_done"
    assert second["tasks"]["eod_post"]["status"] == "already_done"
    assert second["tasks"]["news_fetch"]["status"] == "already_done"
    assert second["tasks"]["meta_sync"]["status"] == "cooldown"
    assert len(events) == 6


def test_patrol_catches_up_previous_session_without_running_eod_post(monkeypatch):
    """次日开盘前/周末发现昨日漏灌：补灌昨日并补算 BSP/策略，但不误跑 eod_post。"""
    wd, state, _ = _install_clean_env(
        monkeypatch,
        watermark="2026-12-11",
        sessions=["2026-12-11", "2026-12-14", "2026-12-15"],
    )
    events: list[str] = []

    async def fake_ingest(params=None):
        events.append(f"kl_ingest:{params['target_date']}")
        state["watermark"] = "2026-12-14"
        return True

    monkeypatch.setattr(eod, "_run_scheduled_ingest", fake_ingest)
    monkeypatch.setattr(
        wd_mod,
        "run_bsp_eod",
        lambda day=None, *, trigger="watchdog": events.append(f"bsp_eod:{day}"),
    )
    monkeypatch.setattr(
        wd_mod,
        "run_strategy_eod",
        lambda target_date=None, *, trigger="watchdog": events.append(f"strategy_eod:{target_date}"),
    )
    monkeypatch.setattr(
        eod,
        "run_post_chain",
        lambda today, *, skip_succeeded_today=False: events.append(f"eod_post:{today}"),
    )
    monkeypatch.setattr(
        wd_mod,
        "run_news_fetch_guarded",
        lambda target_date=None, *, trigger="watchdog": events.append(f"news:{target_date}"),
    )

    res = asyncio.run(wd.patrol(now=datetime(2026, 12, 15, 10, 0, 0)))

    assert events == [
        "kl_ingest:2026-12-14",
        "bsp_eod:2026-12-14",
        "strategy_eod:2026-12-14",
    ]
    assert res["tasks"]["eod_post"]["status"] == "not_due"
    assert res["tasks"]["news_fetch"]["status"] == "not_due"


def test_patrol_retries_partial_ingest_when_last_run_failed(monkeypatch):
    """部分股票已写入当日（水位==expected），但最近一次 kl_ingest 为 failed → 仍发起续跑。"""
    runs = {
        "kl_ingest": [
            {
                "id": 10,
                "kind": "kl_ingest",
                "status": "failed",
                "params": {"target_date": "2026-12-15"},
            }
        ]
    }
    wd, _, _ = _install_clean_env(monkeypatch, watermark="2026-12-15", runs_by_kind=runs)
    called: list[dict] = []

    async def fake_ingest(params=None):
        called.append(params or {})
        return True

    monkeypatch.setattr(eod, "_run_scheduled_ingest", fake_ingest)
    monkeypatch.setattr(wd_mod, "run_bsp_eod", lambda *a, **kw: None)
    monkeypatch.setattr(wd_mod, "run_strategy_eod", lambda *a, **kw: None)
    monkeypatch.setattr(eod, "run_post_chain", lambda *a, **kw: None)
    monkeypatch.setattr(wd_mod, "run_news_fetch_guarded", lambda *a, **kw: None)

    res = asyncio.run(wd.patrol(now=datetime(2026, 12, 15, 20, 0, 0)))

    assert called == [{"trigger": "watchdog", "target_date": "2026-12-15"}]
    assert res["tasks"]["kl_ingest"]["status"] == "triggered"


def test_patrol_skips_active_and_respects_cooldown_and_max_retries(monkeypatch):
    runs = {
        "kl_ingest": [{"id": 1, "kind": "kl_ingest", "status": "running", "params": {}}]
    }
    wd, _, _ = _install_clean_env(monkeypatch, watermark="2026-12-14", runs_by_kind=runs)
    monkeypatch.setattr(wd_mod, "WATCHDOG_RETRY_COOLDOWN_SECONDS", 600.0)
    monkeypatch.setattr(wd_mod, "WATCHDOG_MAX_RETRIES_PER_DAY", 2)

    news_calls: list[datetime] = []

    def fake_news(target_date=None, *, trigger="watchdog"):
        news_calls.append(target_date)
        return {"id": 1, "kind": "news_fetch", "status": "failed"}

    monkeypatch.setattr(wd_mod, "run_news_fetch_guarded", fake_news)

    t0 = datetime(2026, 12, 15, 20, 0, 0)

    async def scenario():
        r1 = await wd.patrol(now=t0)
        r2 = await wd.patrol(now=t0 + timedelta(seconds=60))   # 冷却中
        r3 = await wd.patrol(now=t0 + timedelta(seconds=700))  # 冷却过，第2次
        r4 = await wd.patrol(now=t0 + timedelta(seconds=1400)) # 达到日上限 2 次
        return r1, r2, r3, r4

    r1, r2, r3, r4 = asyncio.run(scenario())

    assert r1["tasks"]["kl_ingest"]["status"] == "already_active"
    assert r1["tasks"]["news_fetch"]["status"] == "triggered"
    assert r2["tasks"]["news_fetch"]["status"] == "cooldown"
    assert r3["tasks"]["news_fetch"]["status"] == "triggered"
    assert r4["tasks"]["news_fetch"]["status"] == "max_retries_reached"
    assert len(news_calls) == 2


def test_patrol_isolates_step_failures_and_respects_feature_flags(monkeypatch):
    wd, _, _ = _install_clean_env(monkeypatch, watermark="2026-12-14")
    monkeypatch.setattr(eod, "EOD_CHAIN_ENABLED", False)
    monkeypatch.setattr(app_module, "BSP_CATCHUP_ENABLED", False)
    monkeypatch.setattr(app_module, "STRATEGY_SCAN_ENABLED", False)
    monkeypatch.setattr(wd_mod, "WATCHDOG_META_SYNC_ENABLED", False)

    def boom_news(*args, **kwargs):
        raise RuntimeError("news exploded")

    monkeypatch.setattr(wd_mod, "run_news_fetch_guarded", boom_news)

    res = asyncio.run(wd.patrol(now=datetime(2026, 12, 15, 20, 0, 0)))

    assert res["tasks"]["kl_ingest"]["status"] == "disabled"
    assert res["tasks"]["bsp_eod"]["status"] == "disabled"
    assert res["tasks"]["strategy_eod"]["status"] == "disabled"
    assert res["tasks"]["eod_post"]["status"] == "disabled"
    assert res["tasks"]["meta_sync"]["status"] == "disabled"
    assert res["tasks"]["news_fetch"]["status"] == "error"


# ---------------------------------------------------------------- 后链断点续跑


def test_run_post_chain_skips_steps_already_succeeded_today(monkeypatch):
    today = "2026-12-15"
    ts_ms = int(datetime(2026, 12, 15, 17, 5, 0).timestamp() * 1000)

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda d: True)
    monkeypatch.setattr(
        eod.task_store,
        "list_runs",
        lambda kind="", status="", limit=50: (
            [{"id": 1, "kind": kind, "status": "succeeded", "started_at": ts_ms}]
            if kind in ("signal_sync", "market_review")
            else []
        ),
    )

    executed: list[str] = []
    monkeypatch.setattr(
        eod,
        "POST_STEPS",
        (
            ("signal_sync", lambda d: "s1"),
            ("outcome_eval", lambda d: "s2"),
            ("market_review", lambda d: "s3"),
        ),
    )
    monkeypatch.setattr(
        eod.task_manager,
        "record",
        lambda kind, fn, params=None: executed.append(kind),
    )

    eod.run_post_chain(today, skip_succeeded_today=True)
    assert executed == ["outcome_eval"]

    # 默认行为保持不变：不传 skip_succeeded_today 时全跑
    executed.clear()
    eod.run_post_chain(today)
    assert executed == ["signal_sync", "outcome_eval", "market_review"]


# ---------------------------------------------------------------- 后台循环保活与退避


def test_watchdog_restarts_crashed_loop_with_backoff(monkeypatch):
    wd, _, _ = _install_clean_env(monkeypatch, watermark="2026-12-15")
    monkeypatch.setattr(wd_mod, "WATCHDOG_ENABLED", False)  # 不起后台 patrol_loop，由测试直调
    monkeypatch.setattr(eod, "EOD_CHAIN_ENABLED", False)
    monkeypatch.setattr(app_module, "BSP_CATCHUP_ENABLED", False)
    monkeypatch.setattr(app_module, "STRATEGY_SCAN_ENABLED", False)
    monkeypatch.setattr(news_task, "NEWS_ENABLED", False)
    monkeypatch.setattr(wd_mod, "WATCHDOG_META_SYNC_ENABLED", False)

    launches = {"count": 0}
    enabled_state = {"disabled_loop": False}

    async def crashing_loop():
        launches["count"] += 1
        raise RuntimeError(f"boom-{launches['count']}")

    async def idle_loop():
        await asyncio.sleep(60)

    wd.register_loop("crasher", crashing_loop, lambda: True)
    wd.register_loop("disabled_one", idle_loop, lambda: enabled_state["disabled_loop"])

    async def scenario():
        await wd.start()
        assert launches["count"] == 0
        await asyncio.sleep(0)  # 让 crashing_loop 第一次跑并崩溃
        assert launches["count"] == 1

        # 第一次崩溃后 patrol 立即拉起，并记录 last_error 与 restarts=1
        r1 = await wd.patrol(now=datetime(2026, 12, 15, 20, 0, 0))
        await asyncio.sleep(0)  # 让重启后的第二次也立即崩溃
        assert launches["count"] == 2
        status1 = wd.get_status()
        assert status1["loops"]["crasher"]["restarts"] == 1
        assert "boom-1" in (status1["loops"]["crasher"]["last_error"] or "")
        assert status1["loops"]["disabled_one"]["running"] is False

        # 紧接着再次巡检：触发指数退避，不会无限重启空转
        r2 = await wd.patrol(now=datetime(2026, 12, 15, 20, 0, 1))
        assert launches["count"] == 2
        assert any(a["action"] == "backoff" for a in r2["loops"])
        await wd.stop()
        return r1, r2

    r1, _ = asyncio.run(scenario())
    assert any(a["loop"] == "crasher" and a["action"] == "restarted" for a in r1["loops"])


# ---------------------------------------------------------------- 过期 BSP 清理门控


def test_bsp_retention_prune_waits_for_all_daily_tasks_then_runs_once(monkeypatch):
    wd, state, runs = _install_clean_env(
        monkeypatch, watermark="2026-12-15", sessions=["2026-12-14", "2026-12-15"]
    )
    monkeypatch.setattr(eod, "EOD_CHAIN_ENABLED", True)
    monkeypatch.setattr(app_module, "BSP_CATCHUP_ENABLED", True)
    monkeypatch.setattr(app_module, "STRATEGY_SCAN_ENABLED", True)
    monkeypatch.setattr(news_task, "NEWS_ENABLED", True)
    monkeypatch.setattr(wd_mod, "WATCHDOG_META_SYNC_ENABLED", False)

    # 先让前几项处于未完成状态：bsp_eod 未成功 → 必须 waiting_tasks，绝不提前清理
    prune_calls: list[str] = []

    def fake_prune(target_date=None, *, trigger="watchdog"):
        prune_calls.append(f"{target_date}:{trigger}")
        runs.setdefault("bsp_retention_prune", []).insert(
            0, {"id": 999, "kind": "bsp_retention_prune", "status": "succeeded", "params": {"target_date": target_date}}
        )
        return {"id": 999, "kind": "bsp_retention_prune", "status": "succeeded"}

    monkeypatch.setattr(wd_mod, "run_bsp_retention_prune", fake_prune)
    monkeypatch.setattr(wd_mod, "run_bsp_eod", lambda *a, **kw: None)
    monkeypatch.setattr(wd_mod, "run_strategy_eod", lambda *a, **kw: None)
    monkeypatch.setattr(eod, "run_post_chain", lambda *a, **kw: None)
    monkeypatch.setattr(wd_mod, "run_news_fetch_guarded", lambda *a, **kw: None)

    now = datetime(2026, 12, 15, 20, 30, 0)
    r1 = asyncio.run(wd.patrol(now=now))
    assert r1["tasks"]["bsp_retention_prune"]["status"] == "waiting_tasks"
    assert "bsp_eod" in r1["tasks"]["bsp_retention_prune"]["pending"]
    assert prune_calls == []

    # 标记当日全部已启用定时任务完成
    state["eod_ok_at"] = now
    runs["bsp_eod"] = [{"id": 1, "kind": "bsp_eod", "status": "succeeded", "params": {"target_date": "2026-12-15"}}]
    runs["strategy_eod"] = [{"id": 2, "kind": "strategy_eod", "status": "succeeded", "params": {"target_date": "2026-12-15"}}]
    runs["news_fetch"] = [{"id": 3, "kind": "news_fetch", "status": "succeeded", "params": {"target_date": "2026-12-15"}}]
    for idx, (kind, _) in enumerate(eod.POST_STEPS, start=10):
        runs[kind] = [{"id": idx, "kind": kind, "status": "succeeded", "params": {"target_date": "2026-12-15"}}]

    r2 = asyncio.run(wd.patrol(now=now + timedelta(minutes=5)))
    assert r2["tasks"]["bsp_retention_prune"]["status"] == "triggered"
    assert prune_calls == ["2026-12-15:watchdog"]

    # 再次巡检：幂等跳过
    r3 = asyncio.run(wd.patrol(now=now + timedelta(minutes=10)))
    assert r3["tasks"]["bsp_retention_prune"]["status"] == "already_done"
    assert prune_calls == ["2026-12-15:watchdog"]
