# -*- coding: utf-8 -*-
"""
企微推送层冒烟测试 — push_store / pushers.webhook / 两个渲染器。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_push_renderer.py

覆盖：
    1. send_markdown 按段落截到 ≤4096 字节并追加截断标记；errcode=0 → ok
    2. 未配置 URL → ok=False / webhook not configured
    3. market_open 指数源失败仍产出其余段，不抛异常
    4. market_close 首日无基线 → 明示；次日新增买卖点 / 翻转形态 → 「较昨日新增」
    5. 日终水位过旧 → 「日终计算未完成」注记
    6. append_log 同日同任务二次 ok 不报错、不重复
    7. 文案纪律：含免责声明，不含「推荐买入/满仓/胜率」

依赖本机 PG（PG_DSN 可覆盖）。临时任务行与远日快照行在 try/finally 清理；
不删除种子任务 market_open / market_close。全程不访问网络（requests.post 与
指数/行情数据源均打桩）。
"""

import os

os.environ.setdefault(
    "PG_DSN",
    "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres",
)

import json
import time
from datetime import date, datetime, time as dtime, timedelta

import psycopg2

from WebAPI.wecom import push_store
from WebAPI.wecom.pushers import market_close, market_open, webhook

DISCLAIMER = "证据充分度，不构成投资建议"
FORBIDDEN = ("推荐买入", "满仓", "胜率")

# 远日快照，避免碰到真实数据
SNAP_DAY1 = date(2001, 1, 2)
SNAP_DAY2 = date(2001, 1, 3)
SNAP_DAY3 = date(2001, 1, 4)
TASK_KEY = "smoke_push_task_%d" % os.getpid()


def _conn():
    return psycopg2.connect(os.environ["PG_DSN"])


def _cleanup_snapshots():
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM push_signal_snapshot WHERE task_date IN (%s, %s, %s)",
                (SNAP_DAY1, SNAP_DAY2, SNAP_DAY3),
            )
        conn.commit()
    finally:
        conn.close()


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


def _restore(obj, name, old):
    setattr(obj, name, old)


def test_send_markdown_truncation():
    """超长内容按段落截断到 ≤4096 字节，追加标记；errcode=0 时 ok。"""
    para = "平安银行放量上攻，买卖点信号与形态结构均在跟踪中。" * 8
    content = "\n\n".join([para] * 12)
    assert len(content.encode("utf-8")) > 4096

    captured = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"errcode": 0, "errmsg": "ok"}

    def fake_post(url, json=None, timeout=None, **kwargs):
        captured["url"] = url
        captured["payload"] = json
        captured["timeout"] = timeout
        return _Resp()

    old = webhook.requests.post
    webhook.requests.post = fake_post
    try:
        res = webhook.send_markdown("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", content)
    finally:
        _restore(webhook.requests, "post", old)

    assert res["ok"] is True, res
    assert captured["timeout"] == (5, 15), captured
    payload = captured["payload"]
    assert payload["msgtype"] == "markdown", payload
    sent = payload["markdown"]["content"]
    assert len(sent.encode("utf-8")) <= 4096, len(sent.encode("utf-8"))
    assert sent.endswith("…（已截断）"), sent[-20:]
    assert sent.count("\n\n") >= 1, "应按段落截断而非硬切字节"
    print("[1] send_markdown 截断 ok (%d bytes)" % len(sent.encode("utf-8")))


def test_send_markdown_no_url():
    res = webhook.send_markdown("", "hello")
    assert res == {"ok": False, "detail": "webhook not configured"}, res
    print("[2] send_markdown 未配置 URL ok")


def _stub_common(mod):
    """给渲染器打桩：指数失败、自选正常、买卖点正常、形态无预测。"""
    def raise_index():
        raise RuntimeError("akshare boom")

    def fake_bsp(**kwargs):
        return {
            "items": [
                {
                    "code": "sz.000001",
                    "name": "平安银行",
                    "kl_type": "K_DAY",
                    "bsp_date": "2026-12-04",
                    "bsp_type": "3a",
                    "is_buy": True,
                    "is_sure": False,
                    "grade_score": 82,
                }
            ],
            "total": 1,
        }

    def fake_patterns(**kwargs):
        return {"items": [], "total": 0}

    def fake_folders():
        return [{"id": 7, "name": "核心池", "codes": ["sh.600000"], "stock_count": 1}]

    def fake_stocks(folder_id):
        return [
            {"code": "sh.600000", "name": "浦发银行", "price": 10.2, "change_pct": 3.2},
            {"code": "sz.000002", "name": "万科A", "price": 8.1, "change_pct": -1.8},
        ]

    mod._fetch_index_quotes = raise_index
    mod._list_folders = fake_folders
    mod._get_folder_stocks = fake_stocks
    mod._query_bsp = fake_bsp
    mod._query_patterns = fake_patterns


def test_render_market_open_segments():
    """指数段失败被省略，自选/关注段仍产出；不抛异常且含免责声明。"""
    _stub_common(market_open)
    md, skip = market_open.render_market_open({"min_grade": 70}, date(2026, 12, 4))
    assert skip is None, skip
    assert md, "至少应产出非空卡片"
    assert "自选异动" in md, md
    assert "今日关注" in md, md
    assert "sz.000001" in md and "3a" in md, md
    assert "上证" not in md, "指数数据源失败时应省略该段: %s" % md
    assert DISCLAIMER in md, md
    for bad in FORBIDDEN:
        assert bad not in md, "文案含禁用词 %s: %s" % (bad, md)
    print("[3] market_open 分段降级 ok")


def test_render_market_open_all_fail_skip():
    """全部数据源失败 → (None, 跳过原因)，不抛出。"""
    def boom(*a, **k):
        raise RuntimeError("down")

    for name in ("_fetch_index_quotes", "_list_folders", "_get_folder_stocks",
                 "_query_bsp", "_query_patterns"):
        setattr(market_open, name, boom)
    md, skip = market_open.render_market_open({}, date(2026, 12, 4))
    assert md is None, md
    assert skip and "数据" in skip, skip
    print("[4] market_open 全失败返回 skip 原因 ok: %s" % skip)


def _collect_stub(keys=None, failed=()):
    """构造 collect_signal_keys 桩：支持 with_status=True 的 (keys, failed) 形态。"""
    keys = keys or {"bsp": set(), "pattern": set()}
    failed = set(failed)

    def fn(days=10, today=None, with_status=False):
        if with_status:
            return keys, set(failed)
        return keys

    return fn


def test_render_market_close_baseline_and_new():
    """首日无基线 → 明示；次日给差分 → 「较昨日新增」列出键。"""
    _stub_common(market_close)
    market_close.collect_signal_keys = _collect_stub()

    market_close.diff_signals = lambda keys, **kw: {
        "new_bsp": [],
        "flipped_patterns": [],
        "has_baseline": False,
    }
    md1, skip1 = market_close.render_market_close({}, date(2026, 12, 4))
    assert skip1 is None and md1, (skip1, md1)
    assert ("首次运行" in md1) or ("无对比基线" in md1), md1

    market_close.diff_signals = lambda keys, **kw: {
        "new_bsp": ["sz.000001|K_DAY|2026-12-04|3a"],
        "flipped_patterns": [
            {
                "code": "sh.600000",
                "kl_type": "K_DAY",
                "pattern_type": "round_bottom",
                "from": "up",
                "to": "down",
            }
        ],
        "has_baseline": True,
    }
    md2, skip2 = market_close.render_market_close({}, date(2026, 12, 4))
    assert skip2 is None and md2, (skip2, md2)
    assert "较昨日新增" in md2, md2
    assert "sz.000001" in md2, md2
    assert "sh.600000" in md2 and "round_bottom" in md2, md2
    assert DISCLAIMER in md2, md2
    for bad in FORBIDDEN:
        assert bad not in md2, "文案含禁用词 %s: %s" % (bad, md2)
    print("[5] market_close 基线与新增 ok")


def test_render_market_close_eod_note():
    """自选代码最新日线全部为昨日 → 市场级水位滞后，带「日终计算未完成」。"""
    _stub_common(market_close)
    today = date(2026, 12, 4)
    old_ms = int(datetime.combine(today - timedelta(days=1), dtime(0, 0)).timestamp() * 1000)
    market_close._kline_last_timestamp = lambda code, kl_type: old_ms
    market_close._eod_marker_is_today = lambda d: True
    market_close.collect_signal_keys = _collect_stub()
    market_close.diff_signals = lambda keys, **kw: {
        "new_bsp": [],
        "flipped_patterns": [],
        "has_baseline": True,
    }
    md, skip = market_close.render_market_close({}, today)
    assert skip is None and md, (skip, md)
    assert "日终计算未完成" in md, md
    assert "状态未知" not in md, md
    print("[6] 日终未完成注记（全部滞后）ok")


def test_render_market_close_market_level_waterline():
    """一只滞后、一只今日已有日线 → 市场级水位到今日，不报「未完成」。"""
    _stub_common(market_close)
    today = date(2026, 12, 4)
    old_ms = int(datetime.combine(today - timedelta(days=1), dtime(0, 0)).timestamp() * 1000)
    today_ms = int(datetime.combine(today, dtime(0, 0)).timestamp() * 1000)
    market_close._kline_last_timestamp = (
        lambda code, kl_type: old_ms if code == "sh.600000" else today_ms
    )
    market_close._eod_marker_is_today = lambda d: True
    market_close.collect_signal_keys = _collect_stub()
    market_close.diff_signals = lambda keys, **kw: {
        "new_bsp": [],
        "flipped_patterns": [],
        "has_baseline": True,
    }
    md, skip = market_close.render_market_close({}, today)
    assert skip is None and md, (skip, md)
    assert "日终计算未完成" not in md, md
    print("[6a] 市场级水位：单只滞后不误报日终未完成 ok")


def test_render_market_close_eod_today_bar_no_note():
    """今日日线（00:00）已存在 + 标记今日 → 两种日终注记都不出现。"""
    _stub_common(market_close)
    today = date(2026, 12, 4)
    today_bar_ms = int(datetime.combine(today, dtime(0, 0)).timestamp() * 1000)
    market_close._kline_last_timestamp = lambda code, kl_type: today_bar_ms
    market_close._eod_marker_is_today = lambda d: True
    market_close.collect_signal_keys = _collect_stub()
    market_close.diff_signals = lambda keys, **kw: {
        "new_bsp": [],
        "flipped_patterns": [],
        "has_baseline": True,
    }
    md, skip = market_close.render_market_close({}, today)
    assert skip is None and md, (skip, md)
    assert "日终计算未完成" not in md, md
    assert "状态未知" not in md, md
    print("[6b] 今日日线 + 今日标记不误报日终 ok")


def test_render_market_close_marker_missing_note():
    """水位已到今日但内存标记不是今天 → 追加「状态未知」注记。"""
    _stub_common(market_close)
    today = date(2026, 12, 4)
    today_bar_ms = int(datetime.combine(today, dtime(0, 0)).timestamp() * 1000)
    market_close._kline_last_timestamp = lambda code, kl_type: today_bar_ms
    market_close._eod_marker_is_today = lambda d: False
    market_close.collect_signal_keys = _collect_stub()
    market_close.diff_signals = lambda keys, **kw: {
        "new_bsp": [],
        "flipped_patterns": [],
        "has_baseline": True,
    }
    md, skip = market_close.render_market_close({}, today)
    assert skip is None and md, (skip, md)
    assert "日终计算未完成" not in md, md
    assert "日终计算状态未知" in md and "以已入库 K 线为准" in md, md
    print("[6c] 标记缺失 + 水位今日 → 状态未知注记 ok")


def test_render_market_close_partial_source_failure():
    """bsp 采集失败：不参与差分、不写快照，也不声称「较昨日新增 ∅」。"""
    _stub_common(market_close)
    market_close.collect_signal_keys = _collect_stub(
        {"bsp": set(), "pattern": {"sh.600000|K_DAY|cup|2026-12-04 14:00|up"}},
        failed={"bsp"},
    )
    captured = {}

    def fake_diff(keys, **kw):
        captured["keys"] = keys
        captured["kinds"] = set(kw.get("kinds") or ())
        captured["today_date"] = kw.get("today_date")
        return {"new_bsp": [], "flipped_patterns": [], "has_baseline": True}

    market_close.diff_signals = fake_diff
    md, skip = market_close.render_market_close({}, date(2026, 12, 4))
    assert skip is None and md, (skip, md)
    assert captured["kinds"] == {"pattern"}, captured
    assert captured["today_date"] == date(2026, 12, 4), captured
    assert "bsp" not in captured["keys"], captured
    assert "买卖点数据源暂不可用" in md, md
    assert "• 买卖点：" not in md, md
    print("[6d] 单类数据源失败不污染差分 ok")


def test_render_market_close_all_sources_failed_partial_card():
    """两类信号源都失败 → 省略差分段并注明暂不可用，其余卡片照常发送。"""
    _stub_common(market_close)
    today = date(2026, 12, 4)
    today_ms = int(datetime.combine(today, dtime(0, 0)).timestamp() * 1000)
    market_close._kline_last_timestamp = lambda code, kl_type: today_ms
    market_close._eod_marker_is_today = lambda d: True
    market_close.collect_signal_keys = _collect_stub(failed={"bsp", "pattern"})
    called = {"diff": False}

    def fake_diff(keys, **kw):
        called["diff"] = True
        return {"new_bsp": [], "flipped_patterns": [], "has_baseline": False}

    market_close.diff_signals = fake_diff
    md, skip = market_close.render_market_close({}, today)
    assert skip is None, skip
    assert md, "差分段失败不应放弃整张卡片"
    assert called["diff"] is False, "全失败时不应写快照/做差分"
    assert "较昨日新增暂不可用" in md, md
    assert "较昨日新增**" not in md, md
    assert "自选异动" in md, md
    print("[6e] 全部信号源失败仍发送其余卡片 ok")


def test_append_log_idempotent_ok():
    """同一 (task_id, task_date) 二次 ok 返回既有行，不抛、不重复。"""
    push_store._ensure_tables()
    task = push_store.upsert_task(
        key=TASK_KEY,
        name="冒烟任务",
        time="09:26",
        params={"min_grade": 70},
    )
    today = date(2001, 1, 2)
    try:
        first = push_store.append_log(task["id"], today, "第一版", "ok", "manual")
        second = push_store.append_log(task["id"], today, "第二版", "ok", "manual")
        assert first["id"] == second["id"], (first, second)
        assert second["content"] == "第一版", second
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM push_log WHERE task_id=%s AND task_date=%s AND status='ok'",
                    (task["id"], today),
                )
                assert cur.fetchone()[0] == 1
        finally:
            conn.close()
        assert push_store.already_ok_today(task["id"], today) is True
        print("[7] append_log 幂等 ok, id=%s" % first["id"])
    finally:
        _cleanup_task()


def test_diff_signals_two_days():
    """真实 PG 差分：首日无基线；次日新增 bsp + outcome 翻转的形态。"""
    _cleanup_snapshots()
    push_store._ensure_tables()
    try:
        day1 = {
            "bsp": {"sz.000001|K_DAY|2026-12-03|3a", "sh.600000|K_DAY|2026-12-03|2"},
            "pattern": {"sz.000001|K_DAY|round_bottom|2026-12-03 10:30|up"},
        }
        d1 = push_store.diff_signals(day1, today_date=SNAP_DAY1)
        assert d1["has_baseline"] is False, d1
        assert d1["new_bsp"] == [] and d1["flipped_patterns"] == [], d1

        day2 = {
            "bsp": {"sz.000001|K_DAY|2026-12-03|3a", "sz.000002|K_DAY|2026-12-04|3b"},
            "pattern": {
                "sz.000001|K_DAY|round_bottom|2026-12-03 10:30|down",
                "sh.600000|K_DAY|cup|2026-12-04 14:00|up",
            },
        }
        d2 = push_store.diff_signals(day2, today_date=SNAP_DAY2)
        assert d2["has_baseline"] is True, d2
        assert d2["new_bsp"] == ["sz.000002|K_DAY|2026-12-04|3b"], d2
        assert len(d2["flipped_patterns"]) == 1, d2
        flip = d2["flipped_patterns"][0]
        assert flip["code"] == "sz.000001" and flip["from"] == "up" and flip["to"] == "down", flip

        # 无 outcome 的形态键（本基线回退格式）不产生翻转
        d3 = push_store.diff_signals(
            {"bsp": set(), "pattern": {"sh.600000|K_DAY|cup|2026-12-04"}},
            today_date=SNAP_DAY3,
        )
        assert d3["flipped_patterns"] == [], d3

        # 只处理 pattern 时：不得删除或写入当日 bsp 快照
        push_store.diff_signals(
            {"bsp": {"sz.999999|K_DAY|2026-12-04|1"}, "pattern": set()},
            today_date=SNAP_DAY2,
            kinds={"pattern"},
        )
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM push_signal_snapshot WHERE task_date=%s AND kind='bsp'",
                    (SNAP_DAY2,),
                )
                assert cur.fetchone()[0] == 2, "未选中的 bsp 快照不应被改写"
                cur.execute(
                    "SELECT COUNT(*) FROM push_signal_snapshot WHERE kind='bsp' AND sig_key LIKE %s",
                    ("sz.999999%",),
                )
                assert cur.fetchone()[0] == 0, "失败类不得写入快照"
        finally:
            conn.close()
        print("[8] diff_signals 两日差分 / 部分 kind 隔离 ok")
    finally:
        _cleanup_snapshots()


def test_collect_signal_keys_reports_pg_failure():
    """PG 探测失败 → (keys 空, failed 含两类)，驱动层据此跳过差分与写入。"""
    old = push_store._pg_available
    push_store._pg_available = lambda: False
    try:
        keys, failed = push_store.collect_signal_keys(with_status=True)
    finally:
        push_store._pg_available = old
    assert keys == {"bsp": set(), "pattern": set()}, keys
    assert failed == {"bsp", "pattern"}, failed
    print("[8b] collect_signal_keys 失败上报 ok")


def test_seeded_tasks_and_copy_discipline():
    """种子任务存在；渲染卡片含免责声明且无禁用词。"""
    tasks = {t["key"]: t for t in push_store.list_tasks()}
    assert "market_open" in tasks and "market_close" in tasks, tasks.keys()
    assert tasks["market_open"]["time"] == "09:26", tasks["market_open"]
    assert tasks["market_close"]["time"] == "17:00", tasks["market_close"]

    _stub_common(market_open)
    md, _ = market_open.render_market_open({}, date(2026, 12, 4))
    assert DISCLAIMER in md
    for bad in FORBIDDEN:
        assert bad not in md
    print("[9] 种子任务与文案纪律 ok")


def main() -> None:
    push_store._ensure_tables()
    _cleanup_snapshots()
    _cleanup_task()
    try:
        test_send_markdown_truncation()
        test_send_markdown_no_url()
        test_render_market_open_segments()
        test_render_market_open_all_fail_skip()
        test_render_market_close_baseline_and_new()
        test_render_market_close_eod_note()
        test_render_market_close_market_level_waterline()
        test_render_market_close_eod_today_bar_no_note()
        test_render_market_close_marker_missing_note()
        test_render_market_close_partial_source_failure()
        test_render_market_close_all_sources_failed_partial_card()
        test_append_log_idempotent_ok()
        test_diff_signals_two_days()
        test_collect_signal_keys_reports_pg_failure()
        test_seeded_tasks_and_copy_discipline()
    finally:
        _cleanup_snapshots()
        _cleanup_task()
    print("\nALL PASS")


if __name__ == "__main__":
    main()
