# -*- coding: utf-8 -*-
"""
企微推送调度器冒烟测试 — push_scheduler（交易日感知 / 补发 / 等日终）+ 按类快照基线。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_push_scheduler.py

覆盖：
    1. 非交易日 → skipped: non_trading_day（并落 push_log）
    2. 当日已 ok → skipped: already_sent（优先于补发窗口）
    3. 时点未到 → skipped: not_due（不落库，避免每次启动刷 skipped 行）
    4. 补发边界：收盘 59/60 分钟补发、61 分钟错过；开盘 15 分钟补发、16 分钟错过
    5. wait_for_eod：marker 昨日 + 水位昨日 → waiting；marker 丢失但水位到今日
       （重启）→ 发送；marker 今日（主判据）→ 即使个股滞后也发送；超过
       「时点 +2 小时」不再等，照常发送（渲染器自带注记）
    5b. 停牌股（水位早）不拖住收盘：市场级取 max（任一抽样个股今日有日线即可）
    6. 发送失败 → status=error，不抛出，push_log 落 error 行；already_ok_today
       瞬时故障按「未发」处理、仍尝试发送
    7. 渲染器 skip_reason → status=skipped 且 detail 原样保留
    7c. 发送前二次复核：渲染后命中当日 ok → skipped: already_sent，零 HTTP
    7d. 未配置 WECOM_GROUP_WEBHOOK → skipped: webhook not configured（非 error）
    8. 按类快照基线（真实 PG）：day1 bsp 采集失败只写 pattern，day2 bsp 成功时
       bsp 仍与更早的有效 bsp 基线差分，不把旧信号全报为「新增」
    9. 交易日历不可用（None）→ 工作日按交易日处理，warning 只记一次
    10. incremental_engine 日终标记；11. push_store.mark_task_run 落库

全程不启动真实循环、不 sleep、不发网络请求（渲染/发送/日志/日历均打桩）。
PG 用例只清理自己写入的远日快照行。
"""

import os

os.environ.setdefault(
    "PG_DSN",
    "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres",
)

import logging
from datetime import date, datetime, timedelta

import psycopg2

from WebAPI.wecom import push_scheduler, push_store

# 远日快照（2002 年，避开 test_push_renderer 的 2001 年行）
SNAP_D0 = date(2002, 2, 4)
SNAP_D1 = date(2002, 2, 5)
SNAP_D2 = date(2002, 2, 6)


# ---- 打桩工具 ----

class Patch:
    """最小属性替换上下文（避免依赖 unittest.mock 的版本差异）。"""

    def __init__(self, obj, name, value):
        self.obj = obj
        self.name = name
        self.value = value

    def __enter__(self):
        self.old = getattr(self.obj, self.name)
        setattr(self.obj, self.name, self.value)
        return self

    def __exit__(self, *exc):
        setattr(self.obj, self.name, self.old)
        return False


def _collector(sink):
    def fake_append_log(task_id, task_date, content, status, detail=None):
        row = {
            "task_id": task_id,
            "task_date": task_date,
            "content": content,
            "status": status,
            "detail": detail,
        }
        sink.append(row)
        return row

    return fake_append_log


def _fake_task(key="market_close", task_id=9001, hhmm="17:00", params=None):
    return {
        "id": task_id,
        "key": key,
        "name": key,
        "time": hhmm,
        "trading_day_only": True,
        "target": "group_webhook",
        "params": params or {},
        "enabled": True,
        "last_run_at": None,
        "last_status": None,
    }


def _sent_exec(sink):
    """run_due_task 的发送层桩：记录调用并返回 sent。"""

    def fake_execute(task, now=None, detail=None):
        sink.append({"task": task, "now": now, "detail": detail})
        return {"status": "sent", "detail": "ok"}

    return fake_execute


def _boom(*a, **k):
    raise AssertionError("不应走到发送层")


def _mark_collector(sink):
    def fake_mark(task_id, status):
        sink.append((task_id, status))
        return True

    return fake_mark


def _no_already(tid, d=None):
    return False


def _run(task, now, *, trading=True, already=False, logs=None, execs=None):
    """在受控环境下执行 run_due_task。"""
    logs = logs if logs is not None else []
    execs = execs if execs is not None else []
    with Patch(push_scheduler, "is_trading_day", lambda d: trading), \
            Patch(push_scheduler, "already_ok_today", lambda tid, d=None: already), \
            Patch(push_scheduler, "append_log", _collector(logs)), \
            Patch(push_scheduler, "execute_task", _sent_exec(execs)):
        res = push_scheduler.run_due_task(task, now)
    return res, logs, execs


# ---- 1-4 timing ----

def test_non_trading_day_skipped():
    logs = []
    with Patch(push_scheduler, "is_trading_day", lambda d: False), \
            Patch(push_scheduler, "append_log", _collector(logs)), \
            Patch(push_scheduler, "execute_task", _boom):
        res = push_scheduler.run_due_task(_fake_task(), datetime(2026, 12, 5, 9, 30))
    assert res == {"status": "skipped", "detail": "non_trading_day"}, res
    assert logs and logs[-1]["status"] == "skipped", logs
    assert logs[-1]["detail"] == "non_trading_day", logs[-1]
    print("[1] 非交易日 skipped ok")


def test_already_sent_skipped_before_window_check():
    # 18:30 已超出 60 分钟补发窗口，但已发过 → 仍报 already_sent
    res, logs, _ = _run(_fake_task(), datetime(2026, 12, 4, 18, 30), already=True)
    assert res == {"status": "skipped", "detail": "already_sent"}, res
    assert logs[-1]["detail"] == "already_sent", logs
    print("[2] 当日已 ok skipped ok")


def test_not_due_skipped_without_log_row():
    res, logs, execs = _run(_fake_task(), datetime(2026, 12, 4, 16, 59))
    assert res == {"status": "skipped", "detail": "not_due"}, res
    assert logs == [], "not_due 不应写 push_log（避免重启刷行）: %s" % logs
    assert execs == [], execs
    print("[3] 时点未到 skipped ok")


def test_catch_up_window_boundaries():
    # 收盘：59 / 60 分钟补发，61 分钟错过（关掉等日终，只测补发窗口）
    no_eod = {"wait_for_eod": False}
    res, _, execs = _run(_fake_task("market_close", hhmm="17:00", params=no_eod),
                         datetime(2026, 12, 4, 17, 59))
    assert res["status"] == "sent" and len(execs) == 1, (res, execs)

    res, _, execs = _run(_fake_task("market_close", hhmm="17:00", params=no_eod),
                         datetime(2026, 12, 4, 18, 0))
    assert res["status"] == "sent" and len(execs) == 1, (res, execs)

    logs = []
    res, logs, execs = _run(_fake_task("market_close", hhmm="17:00", params=no_eod),
                            datetime(2026, 12, 4, 18, 1), logs=logs)
    assert res == {"status": "skipped", "detail": "missed"}, res
    assert execs == [], execs
    assert logs and logs[-1]["status"] == "skipped" and logs[-1]["detail"] == "missed", logs

    # 开盘：15 分钟补发，16 分钟错过
    res, _, execs = _run(_fake_task("market_open", hhmm="09:26"),
                         datetime(2026, 12, 4, 9, 41))
    assert res["status"] == "sent" and len(execs) == 1, (res, execs)

    res, _, execs = _run(_fake_task("market_open", hhmm="09:26"),
                         datetime(2026, 12, 4, 9, 42))
    assert res == {"status": "skipped", "detail": "missed"}, res
    assert execs == [], execs
    print("[4] 补发边界（59/60/61 分钟；15/16 分钟）ok")


# ---- 5 wait_for_eod ----

def test_wait_for_eod_then_send_after_mark():
    import WebAPI.incremental_engine as ie

    old_eod = ie._last_eod_ok_at
    old_latest = push_scheduler._latest_kline_date
    today = date(2026, 12, 4)
    yesterday = today - timedelta(days=1)
    try:
        push_scheduler._WAITING.clear()
        # 1) marker 昨日 + 水位昨日 → 等待
        ie._last_eod_ok_at = datetime(2026, 12, 3, 16, 35)
        push_scheduler._latest_kline_date = lambda d: yesterday
        logs, execs = [], []
        task_a = _fake_task("market_close", task_id=9101,
                            params={"wait_for_eod": True})
        res, logs, execs = _run(task_a, datetime(2026, 12, 4, 17, 5),
                                logs=logs, execs=execs)
        assert res == {"status": "waiting", "detail": "eod_pending"}, res
        assert logs == [] and execs == [], (logs, execs)

        # 2) marker 丢失但水位已到今日（重启/引擎标记未恢复）→ 不等待，发送
        push_scheduler._latest_kline_date = lambda d: today
        res, _, execs = _run(task_a, datetime(2026, 12, 4, 17, 10))
        assert res["status"] == "sent" and len(execs) == 1, (res, execs)

        # 3) marker 今日已成功 → 即使水位仍旧（个股滞后）也不等待（主判据）
        ie.mark_eod_ok(datetime(2026, 12, 4, 17, 11))
        push_scheduler._latest_kline_date = lambda d: yesterday
        res, _, execs = _run(task_a, datetime(2026, 12, 4, 17, 15))
        assert res["status"] == "sent" and len(execs) == 1, (res, execs)

        # 4) wait_for_eod=False 不等待
        ie._last_eod_ok_at = None
        res, _, execs = _run(
            _fake_task("market_close", task_id=9102, params={"wait_for_eod": False}),
            datetime(2026, 12, 4, 17, 5),
        )
        assert res["status"] == "sent", res

        # 5) 一直等到「时点 +2 小时」→ 不再等，照常发送（渲染器自带日终注记）；
        # 等日终状态使其不受 60 分钟补发窗口限制。
        ie._last_eod_ok_at = datetime(2026, 12, 3, 16, 35)
        task_c = _fake_task("market_close", task_id=9103,
                            params={"wait_for_eod": True})
        res, _, _ = _run(task_c, datetime(2026, 12, 4, 17, 5))
        assert res["status"] == "waiting", res
        res, _, execs = _run(task_c, datetime(2026, 12, 4, 19, 1))
        assert res["status"] == "sent" and len(execs) == 1, (res, execs)
        print("[5] wait_for_eod 等待/发送/截止 ok")
    finally:
        ie._last_eod_ok_at = old_eod
        push_scheduler._latest_kline_date = old_latest
        push_scheduler._WAITING.clear()


# ---- 5b 等日终水位聚合 ----

def test_eod_pending_market_level_and_marker_primary():
    """停牌股滞后不应拖住收盘；marker 当天已成功是主判据。"""
    import WebAPI.incremental_engine as ie

    from WebAPI.wecom.pushers import common

    old = (
        ie._last_eod_ok_at,
        push_scheduler._stock_last_bar_date,
        common.collect_watchlist,
    )
    today = date(2026, 12, 4)
    yesterday = today - timedelta(days=1)
    try:
        push_scheduler._WAITING.clear()
        common.collect_watchlist = lambda *a, **k: [
            {"code": "SUSP"}, {"code": "OK"}
        ]
        # 重启场景（marker 丢失）：停牌股滞后、另一只今日已有日线 → 视为已入库
        ie._last_eod_ok_at = None
        push_scheduler._stock_last_bar_date = (
            lambda code: yesterday if code == "SUSP" else today
        )
        assert push_scheduler._latest_kline_date(today) == today
        assert push_scheduler._eod_pending(today) is False
        res, _, execs = _run(
            _fake_task("market_close", params={"wait_for_eod": True}),
            datetime(2026, 12, 4, 17, 5),
        )
        assert res["status"] == "sent" and len(execs) == 1, (res, execs)

        # 抽样个股全部滞后 → 仍需等待
        push_scheduler._stock_last_bar_date = lambda code: yesterday
        assert push_scheduler._latest_kline_date(today) == yesterday
        assert push_scheduler._eod_pending(today) is True
        res, _, execs = _run(
            _fake_task("market_close", params={"wait_for_eod": True}),
            datetime(2026, 12, 4, 17, 6),
        )
        assert res["status"] == "waiting", res

        # marker 当天已成功 → 即使个股全部滞后也不再等待（主判据）
        ie.mark_eod_ok(datetime(2026, 12, 4, 17, 1))
        assert push_scheduler._eod_pending(today) is False
        print("[5b] 等日终：marker 主判 + 市场级水位（停牌股不拖住）ok")
    finally:
        (
            ie._last_eod_ok_at,
            push_scheduler._stock_last_bar_date,
            common.collect_watchlist,
        ) = old
        push_scheduler._WAITING.clear()


def test_task_loop_retries_error_in_catch_up_window():
    """run_due_task 返回 error 且仍在补发窗口内 → 300 秒后重试；窗口外不重试。"""
    import asyncio as real_asyncio

    class _Stop(real_asyncio.CancelledError):
        pass

    def _run_case(now: datetime, allow_retries: int):
        statuses = [{"status": "error", "detail": "HTTP 500"}] * 5
        calls: list[datetime] = []
        sleeps: list[float] = []

        def fake_run(task, now_arg):
            calls.append(now_arg)
            return statuses.pop(0) if statuses else {"status": "error", "detail": "x"}

        async def fake_sleep(delay):
            sleeps.append(delay)
            if delay == 0.0:
                return
            if delay == 300.0 and sleeps.count(300.0) <= allow_retries:
                return
            raise _Stop

        class _Shim:
            sleep = staticmethod(fake_sleep)
            to_thread = staticmethod(real_asyncio.to_thread)
            CancelledError = real_asyncio.CancelledError

        class _FakeDateTime:
            @staticmethod
            def now():
                return now

        async def _run_loop():
            with Patch(push_scheduler, "run_due_task", fake_run), \
                    Patch(push_scheduler, "asyncio", _Shim), \
                    Patch(push_scheduler, "datetime", _FakeDateTime):
                try:
                    await push_scheduler._task_loop(
                        _fake_task(params={"wait_for_eod": False})
                    )
                except _Stop:
                    pass

        real_asyncio.run(_run_loop())
        return calls, sleeps

    # 补发窗口内（17:05，任务 17:00）：error 后 300 秒重试一次，共执行 2 次
    calls, sleeps = _run_case(datetime(2026, 12, 4, 17, 5), allow_retries=1)
    assert len(calls) == 2, calls
    assert sleeps[0] == 0.0 and sleeps[1] == 300.0, sleeps

    # 窗口外（18:30，任务 17:00）：不重试，睡到下一时点
    calls, sleeps = _run_case(datetime(2026, 12, 4, 18, 30), allow_retries=0)
    assert len(calls) == 1, calls
    assert sleeps[0] == 0.0 and sleeps[1] > 300.0, sleeps
    print("[5c] 瞬时 error：窗口内 300s 重试 / 窗口外睡到下一时点 ok")


# ---- 6-7 execute_task ----

def test_send_failure_logged_no_raise():
    logs, marks = [], []
    task = _fake_task("market_close")
    today = date(2026, 12, 4)

    def fake_render(params, day):
        return "**收盘速览**", None

    with Patch(push_scheduler, "RENDERERS", {"market_close": fake_render}), \
            Patch(push_scheduler, "send_markdown",
                  lambda url, content: {"ok": False, "detail": "HTTP 500"}), \
            Patch(push_scheduler, "already_ok_today", _no_already), \
            Patch(push_scheduler, "append_log", _collector(logs)), \
            Patch(push_scheduler, "mark_task_run", _mark_collector(marks)), \
            Patch(os, "environ", dict(os.environ, WECOM_GROUP_WEBHOOK="https://example/hook")):
        res = push_scheduler.execute_task(task, now=datetime(2026, 12, 4, 17, 0))

    assert res["status"] == "error", res
    assert "HTTP 500" in res["detail"], res
    assert len(logs) == 1, logs
    assert logs[0]["status"] == "error" and logs[0]["task_date"] == today, logs[0]
    assert marks == [(task["id"], "error")], marks
    print("[6] 发送失败落 error、不抛出、更新 last_status ok")


def test_already_ok_db_error_still_sends():
    """already_ok_today 瞬时故障按「未发」处理，当日推送仍会尝试发送。"""
    logs, execs = [], []

    def boom(tid, d=None):
        raise RuntimeError("PG down")

    with Patch(push_scheduler, "is_trading_day", lambda d: True), \
            Patch(push_scheduler, "already_ok_today", boom), \
            Patch(push_scheduler, "append_log", _collector(logs)), \
            Patch(push_scheduler, "execute_task", _sent_exec(execs)):
        res = push_scheduler.run_due_task(
            _fake_task(params={"wait_for_eod": False}), datetime(2026, 12, 4, 17, 0)
        )
    assert res["status"] == "sent" and len(execs) == 1, (res, execs)
    print("[6b] already_ok_today 故障失败开放、仍发送 ok")


def test_renderer_skip_reason():
    logs, marks = [], []
    reason = "无指数/自选/关注数据，跳过本次推送"

    def fake_render(params, day):
        return None, reason

    with Patch(push_scheduler, "RENDERERS", {"market_close": fake_render}), \
            Patch(push_scheduler, "send_markdown", _boom), \
            Patch(push_scheduler, "append_log", _collector(logs)), \
            Patch(push_scheduler, "mark_task_run", _mark_collector(marks)):
        res = push_scheduler.execute_task(_fake_task(), now=datetime(2026, 12, 4, 17, 0))

    assert res == {"status": "skipped", "detail": reason}, res
    assert len(logs) == 1 and logs[0]["status"] == "skipped", logs
    assert logs[0]["detail"] == reason, logs[0]
    assert marks and marks[-1][1] == "skipped", marks
    print("[7] 渲染器 skip 原因 → skipped ok")


def test_send_success_logs_ok_and_uses_env_webhook():
    logs, marks = [], []
    seen = {}

    def fake_send(url, content):
        seen["url"] = url
        seen["content"] = content
        return {"ok": True, "detail": "ok"}

    with Patch(push_scheduler, "RENDERERS",
               {"market_close": lambda p, d: ("**收盘速览**", None)}), \
            Patch(push_scheduler, "send_markdown", fake_send), \
            Patch(push_scheduler, "already_ok_today", _no_already), \
            Patch(push_scheduler, "append_log", _collector(logs)), \
            Patch(push_scheduler, "mark_task_run", _mark_collector(marks)), \
            Patch(os, "environ", dict(os.environ, WECOM_GROUP_WEBHOOK="https://example/hook")):
        res = push_scheduler.execute_task(_fake_task(), now=datetime(2026, 12, 4, 17, 0))

    assert res["status"] == "sent", res
    assert seen["url"] == "https://example/hook", seen
    assert seen["content"] == "**收盘速览**", seen
    assert len(logs) == 1 and logs[0]["status"] == "ok", logs
    assert marks and marks[-1][1] == "ok", marks
    print("[7b] 发送成功落 ok、读取 WECOM_GROUP_WEBHOOK、更新 last_status ok")


def test_second_check_before_send_skips():
    """渲染后、HTTP 前二次复核：命中当日 ok → skipped，且不发 HTTP。"""
    logs, marks, sends = [], [], []
    states = iter([False, True])  # 第一次（决策）未发；第二次（发送前）已发

    def already(tid, d=None):
        return next(states)

    def fake_send(url, content):
        sends.append(url)
        return {"ok": True, "detail": "ok"}

    with Patch(push_scheduler, "is_trading_day", lambda d: True), \
            Patch(push_scheduler, "already_ok_today", already), \
            Patch(push_scheduler, "RENDERERS",
                   {"market_close": lambda p, d: ("**收盘速览**", None)}), \
            Patch(push_scheduler, "send_markdown", fake_send), \
            Patch(push_scheduler, "append_log", _collector(logs)), \
            Patch(push_scheduler, "mark_task_run", _mark_collector(marks)), \
            Patch(os, "environ", dict(os.environ, WECOM_GROUP_WEBHOOK="https://example/hook")):
        res = push_scheduler.run_due_task(
            _fake_task(params={"wait_for_eod": False}), datetime(2026, 12, 4, 17, 0)
        )

    assert res == {"status": "skipped", "detail": "already_sent"}, res
    assert sends == [], "二次复核命中时不应发 HTTP: %s" % sends
    assert logs and logs[-1]["status"] == "skipped", logs
    assert logs[-1]["detail"] == "already_sent", logs[-1]
    print("[7c] 发送前二次复核 → already_sent、零 HTTP ok")


def test_webhook_not_configured_is_skipped():
    """未配置 WECOM_GROUP_WEBHOOK → skipped: webhook not configured（不是 error）。"""
    logs, marks = [], []
    env = {k: v for k, v in os.environ.items() if k != "WECOM_GROUP_WEBHOOK"}

    with Patch(push_scheduler, "RENDERERS",
               {"market_close": lambda p, d: ("**收盘速览**", None)}), \
            Patch(push_scheduler, "send_markdown", _boom), \
            Patch(push_scheduler, "already_ok_today", _no_already), \
            Patch(push_scheduler, "append_log", _collector(logs)), \
            Patch(push_scheduler, "mark_task_run", _mark_collector(marks)), \
            Patch(os, "environ", env):
        res = push_scheduler.execute_task(_fake_task(), now=datetime(2026, 12, 4, 17, 0))

    assert res == {"status": "skipped", "detail": "webhook not configured"}, res
    assert logs and logs[-1]["status"] == "skipped", logs
    assert logs[-1]["detail"] == "webhook not configured", logs[-1]
    assert marks and marks[-1][1] == "skipped", marks
    print("[7d] 未配置 webhook → skipped ok")


# ---- 8 按类快照基线（真实 PG） ----

def _conn():
    return psycopg2.connect(os.environ["PG_DSN"])


def _cleanup_snapshots():
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM push_signal_snapshot WHERE task_date IN (%s, %s, %s)",
                (SNAP_D0, SNAP_D1, SNAP_D2),
            )
        conn.commit()
    finally:
        conn.close()


def test_snapshot_baseline_per_kind():
    """day1 bsp 采集失败（只写 pattern），day2 bsp 仍与 D0 的 bsp 基线差分。"""
    push_store._ensure_tables()
    _cleanup_snapshots()
    try:
        d0 = push_store.diff_signals(
            {"bsp": {"A|K_DAY|2026-01-01|3a", "B|K_DAY|2026-01-01|2"},
             "pattern": {"P|K_DAY|cup|2026-01-01"}},
            today_date=SNAP_D0,
        )
        assert d0["has_baseline"] is False, d0

        # day1：bsp 数据源失败 → 渲染器从 kinds 中剔除 bsp，只写 pattern
        d1 = push_store.diff_signals(
            {"pattern": {"P|K_DAY|cup|2026-01-01", "Q|K_DAY|cup|2026-01-02"}},
            today_date=SNAP_D1,
            kinds={"pattern"},
        )
        assert d1["has_baseline"] is True, d1

        # 按类基线：bsp 取 D0（D1 没有 bsp 行），pattern 取 D1
        conn = _conn()
        try:
            with conn.cursor() as cur:
                days, keys = push_store._load_snapshot(
                    cur, SNAP_D2, {"bsp", "pattern"}
                )
        finally:
            conn.close()
        assert days == {"bsp": SNAP_D0, "pattern": SNAP_D1}, days
        assert keys["bsp"] == {"A|K_DAY|2026-01-01|3a", "B|K_DAY|2026-01-01|2"}, keys
        assert keys["pattern"] == {
            "P|K_DAY|cup|2026-01-01", "Q|K_DAY|cup|2026-01-02"
        }, keys

        # day2：bsp 恢复；只有 C 是新增，A/B 不得被报为新增
        d2 = push_store.diff_signals(
            {"bsp": {"A|K_DAY|2026-01-01|3a", "B|K_DAY|2026-01-01|2",
                     "C|K_DAY|2026-01-02|3b"},
             "pattern": {"P|K_DAY|cup|2026-01-01", "Q|K_DAY|cup|2026-01-02"}},
            today_date=SNAP_D2,
        )
        assert d2["has_baseline"] is True, d2
        assert d2["new_bsp"] == ["C|K_DAY|2026-01-02|3b"], d2
        print("[8] 按类快照基线（bsp 缺日不重置基线）ok")
    finally:
        _cleanup_snapshots()


# ---- 9 交易日历失败开放 ----

class _CountingHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_calendar_unavailable_failure_open():
    old = (push_scheduler._CAL_LOADED, push_scheduler._CAL, push_scheduler._CAL_WARNED)
    handler = _CountingHandler()
    logger = logging.getLogger("wecom.push")
    logger.addHandler(handler)
    try:
        push_scheduler._CAL_LOADED = False
        push_scheduler._CAL = None
        push_scheduler._CAL_WARNED = False
        with Patch(push_scheduler, "get_calendar", lambda: None):
            assert push_scheduler.is_trading_day(date(2026, 12, 4)) is True
            assert push_scheduler.is_trading_day(date(2026, 12, 7)) is True
            # 工作日按交易日、周末仍休息
            assert push_scheduler.is_trading_day(date(2026, 12, 5)) is False
        warnings = [r for r in handler.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1, "warning 只应记一次: %d" % len(warnings)
        print("[9] 日历不可用失败开放（工作日 True、warning 一次）ok")
    finally:
        logger.removeHandler(handler)
        push_scheduler._CAL_LOADED, push_scheduler._CAL, push_scheduler._CAL_WARNED = old


def test_eod_marker_roundtrip():
    import WebAPI.incremental_engine as ie

    old = ie._last_eod_ok_at
    try:
        ie.mark_eod_ok(datetime(2026, 12, 4, 16, 35))
        assert ie.get_last_eod_ok_at() == datetime(2026, 12, 4, 16, 35)
        ie.mark_eod_ok()
        assert isinstance(ie.get_last_eod_ok_at(), datetime)
        print("[10] incremental_engine 日终完成标记 ok")
    finally:
        ie._last_eod_ok_at = old


# ---- 11 last_run_at / last_status（真实 PG） ----

TASK_KEY = "smoke_push_sched_%d" % os.getpid()


def _cleanup_task():
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM push_task WHERE key = %s", (TASK_KEY,))
            row = cur.fetchone()
            if row:
                cur.execute("DELETE FROM push_log WHERE task_id = %s", (row[0],))
                cur.execute("DELETE FROM push_task WHERE id = %s", (row[0],))
        conn.commit()
    finally:
        conn.close()


def test_mark_task_run_persists():
    """mark_task_run 写入 last_run_at/last_status；不存在的任务返回 False。"""
    push_store._ensure_tables()
    _cleanup_task()
    task = push_store.upsert_task(key=TASK_KEY, name="调度冒烟", time="17:00")
    try:
        assert push_store.mark_task_run(task["id"], "skipped") is True
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT last_status, last_run_at FROM push_task WHERE id = %s",
                    (task["id"],),
                )
                status, run_at = cur.fetchone()
        finally:
            conn.close()
        assert status == "skipped" and run_at is not None, (status, run_at)
        assert push_store.mark_task_run(-1, "ok") is False
        print("[11] mark_task_run 落 last_run_at/last_status ok")
    finally:
        _cleanup_task()


def main() -> None:
    _cleanup_snapshots()
    push_store._ensure_tables()
    try:
        test_non_trading_day_skipped()
        test_already_sent_skipped_before_window_check()
        test_not_due_skipped_without_log_row()
        test_catch_up_window_boundaries()
        test_wait_for_eod_then_send_after_mark()
        test_eod_pending_market_level_and_marker_primary()
        test_task_loop_retries_error_in_catch_up_window()
        test_send_failure_logged_no_raise()
        test_already_ok_db_error_still_sends()
        test_renderer_skip_reason()
        test_send_success_logs_ok_and_uses_env_webhook()
        test_second_check_before_send_skips()
        test_webhook_not_configured_is_skipped()
        test_snapshot_baseline_per_kind()
        test_calendar_unavailable_failure_open()
        test_eod_marker_roundtrip()
        test_mark_task_run_persists()
    finally:
        _cleanup_snapshots()
        _cleanup_task()
    print("\nALL PASS")


if __name__ == "__main__":
    main()
