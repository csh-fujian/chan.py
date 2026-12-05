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
    5. wait_for_eod：日终水位未到今日 → waiting；mark_eod_ok(今天) 后发送；
       超过「时点 +2 小时」不再等，照常发送（渲染器自带注记）
    6. 发送失败 → status=error，不抛出，push_log 落 error 行
    7. 渲染器 skip_reason → status=skipped 且 detail 原样保留
    8. 按类快照基线（真实 PG）：day1 bsp 采集失败只写 pattern，day2 bsp 成功时
       bsp 仍与更早的有效 bsp 基线差分，不把旧信号全报为「新增」
    9. 交易日历不可用（None）→ 工作日按交易日处理，warning 只记一次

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
        # 昨日已跑过日终；K 线水位也已到昨日 → 等待
        ie._last_eod_ok_at = datetime(2026, 12, 3, 16, 35)
        push_scheduler._latest_kline_date = lambda d: yesterday
        logs, execs = [], []
        task_a = _fake_task("market_close", task_id=9101,
                            params={"wait_for_eod": True})
        res, logs, execs = _run(task_a, datetime(2026, 12, 4, 17, 5),
                                logs=logs, execs=execs)
        assert res == {"status": "waiting", "detail": "eod_pending"}, res
        assert logs == [] and execs == [], (logs, execs)

        # K 线水位仍旧 → 继续等
        ie.mark_eod_ok(datetime(2026, 12, 4, 17, 1))
        res, _, execs = _run(task_a, datetime(2026, 12, 4, 17, 10))
        assert res["status"] == "waiting", res

        # K 线水位到今日 + 日终已成功 → 发送
        push_scheduler._latest_kline_date = lambda d: today
        res, _, execs = _run(task_a, datetime(2026, 12, 4, 17, 15))
        assert res["status"] == "sent" and len(execs) == 1, (res, execs)

        # wait_for_eod=False 不等待
        ie._last_eod_ok_at = None
        push_scheduler._latest_kline_date = lambda d: yesterday
        res, _, execs = _run(
            _fake_task("market_close", task_id=9102, params={"wait_for_eod": False}),
            datetime(2026, 12, 4, 17, 5),
        )
        assert res["status"] == "sent", res

        # 一直等到「时点 +2 小时」→ 不再等，照常发送（渲染器自带日终注记）；
        # 等日终状态使其不受 60 分钟补发窗口限制。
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


# ---- 6-7 execute_task ----

def test_send_failure_logged_no_raise():
    logs = []
    task = _fake_task("market_close")
    today = date(2026, 12, 4)

    def fake_render(params, day):
        return "**收盘速览**", None

    with Patch(push_scheduler, "RENDERERS", {"market_close": fake_render}), \
            Patch(push_scheduler, "send_markdown",
                  lambda url, content: {"ok": False, "detail": "HTTP 500"}), \
            Patch(push_scheduler, "append_log", _collector(logs)):
        res = push_scheduler.execute_task(task, now=datetime(2026, 12, 4, 17, 0))

    assert res["status"] == "error", res
    assert "HTTP 500" in res["detail"], res
    assert len(logs) == 1, logs
    assert logs[0]["status"] == "error" and logs[0]["task_date"] == today, logs[0]
    print("[6] 发送失败落 error、不抛出 ok")


def test_renderer_skip_reason():
    logs = []
    reason = "无指数/自选/关注数据，跳过本次推送"

    def fake_render(params, day):
        return None, reason

    with Patch(push_scheduler, "RENDERERS", {"market_close": fake_render}), \
            Patch(push_scheduler, "send_markdown", _boom), \
            Patch(push_scheduler, "append_log", _collector(logs)):
        res = push_scheduler.execute_task(_fake_task(), now=datetime(2026, 12, 4, 17, 0))

    assert res == {"status": "skipped", "detail": reason}, res
    assert len(logs) == 1 and logs[0]["status"] == "skipped", logs
    assert logs[0]["detail"] == reason, logs[0]
    print("[7] 渲染器 skip 原因 → skipped ok")


def test_send_success_logs_ok_and_uses_env_webhook():
    logs = []
    seen = {}

    def fake_send(url, content):
        seen["url"] = url
        seen["content"] = content
        return {"ok": True, "detail": "ok"}

    with Patch(push_scheduler, "RENDERERS",
               {"market_close": lambda p, d: ("**收盘速览**", None)}), \
            Patch(push_scheduler, "send_markdown", fake_send), \
            Patch(push_scheduler, "append_log", _collector(logs)), \
            Patch(os, "environ", dict(os.environ, WECOM_GROUP_WEBHOOK="https://example/hook")):
        res = push_scheduler.execute_task(_fake_task(), now=datetime(2026, 12, 4, 17, 0))

    assert res["status"] == "sent", res
    assert seen["url"] == "https://example/hook", seen
    assert seen["content"] == "**收盘速览**", seen
    assert len(logs) == 1 and logs[0]["status"] == "ok", logs
    print("[7b] 发送成功落 ok、读取 WECOM_GROUP_WEBHOOK ok")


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


def main() -> None:
    _cleanup_snapshots()
    push_store._ensure_tables()
    try:
        test_non_trading_day_skipped()
        test_already_sent_skipped_before_window_check()
        test_not_due_skipped_without_log_row()
        test_catch_up_window_boundaries()
        test_wait_for_eod_then_send_after_mark()
        test_send_failure_logged_no_raise()
        test_renderer_skip_reason()
        test_send_success_logs_ok_and_uses_env_webhook()
        test_snapshot_baseline_per_kind()
        test_calendar_unavailable_failure_open()
        test_eod_marker_roundtrip()
    finally:
        _cleanup_snapshots()
    print("\nALL PASS")


if __name__ == "__main__":
    main()
