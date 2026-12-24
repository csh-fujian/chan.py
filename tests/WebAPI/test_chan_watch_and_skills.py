# -*- coding: utf-8 -*-
"""单元测试：缠论盘中监测、自然日会话过期、Skill/ToolRegistry 与企微命令。"""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

_BJ = timezone(timedelta(hours=8))


def test_session_store_midnight_sql():
    from WebAPI.wecom import session_store

    src = inspect.getsource(session_store.get_open_session)
    assert "Asia/Shanghai" in src
    assert "::date" in src
    assert "24 hours" not in src


def test_skill_loader_and_disclaimer_compliance():
    from WebAPI.agents import skill_loader
    from WebAPI.agents.tools import skill_tools
    from WebAPI.disclaimer import assert_no_forbidden

    skills = skill_loader.reload_skills()
    expected = {
        "theme-ebb-strategy",
        "chan-theory-analysis",
        "mainline-and-leaders",
        "market-regime-judge",
        "intraday-trade-screener",
    }
    assert expected.issubset(set(skills.keys()))
    for name in expected:
        res = skill_tools.load_skill(name)
        assert res["ok"] is True
        assert res["instructions"]
        assert_no_forbidden(res["instructions"])
        assert_no_forbidden(res["description"])

    listed = skill_tools.list_skills()
    assert listed["ok"] is True
    assert listed["count"] >= 5


def test_tool_registry_mcp_and_runner_skill_unlocking():
    from WebAPI.agents import context, runner
    from WebAPI.agents.registry import AGENTS
    from WebAPI.agents.tool_registry import default_registry

    spec = AGENTS["fallback"]
    # 未开 skills 时，fallback 仍遵守原合同不允许调工具
    msg, ok, _ = runner._call_tool(spec, "load_skill", '{"name":"market-regime-judge"}', "viewer")
    assert ok is False
    assert "不在当前能力范围内" in msg

    # 开启 skills 后，可加载 Skill 且服务端注入 user_id 覆盖模型伪造值
    msg2, ok2, _ = runner._call_tool(
        spec,
        "load_skill",
        '{"name":"market-regime-judge"}',
        "viewer",
        user_id=9,
        enable_skills=True,
    )
    assert ok2 is True
    assert "市场行情" in msg2

    # 测试动态挂载外部 MCP 工具
    default_registry.register_mcp_tools(
        "demo",
        [{"name": "ping", "description": "demo ping", "inputSchema": {"type": "object", "properties": {"x": {"type": "string"}}}}],
        lambda tool_name, args: {"tool": tool_name, "echo": args.get("x")},
        min_role="viewer",
    )
    try:
        mcp_msg, mcp_ok, _ = runner._call_tool(
            spec,
            "mcp.demo.ping",
            '{"x": "ok", "user_id": 999}',
            "viewer",
            user_id=7,
            enable_skills=True,
        )
        assert mcp_ok is True
        assert "ping" in mcp_msg
        assert "999" not in mcp_msg
    finally:
        default_registry.unregister_source("mcp:demo")

    # context.build_messages 按开关注入技能目录
    msgs_off = context.build_messages({}, [], "hi", spec, "2026-12-16", "viewer", include_skills=False)
    msgs_on = context.build_messages({}, [], "hi", spec, "2026-12-16", "viewer", include_skills=True)
    assert "theme-ebb-strategy" not in msgs_off[0]["content"]
    assert "theme-ebb-strategy" in msgs_on[0]["content"]
    assert "market-regime-judge" in msgs_on[0]["content"]


def test_chan_watch_subscription_and_wecom_commands(monkeypatch):
    from WebAPI.chan_watch import service, watch_store
    from WebAPI.wecom import handler

    watch_store.clear_memory_store()
    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "_tables_ensured_key", None)
    monkeypatch.setattr(
        service.stock_store,
        "list_stocks",
        lambda q="", page=1, page_size=10: {
            "items": [{"code": "sz.000062", "name": "深圳华强"}]
        }
        if "华强" in q
        else {"items": []},
    )

    # 快捷命令正则已停用：均交由大模型通过工具调用执行
    assert handler._match_command("绑定深圳华强的缠论监测") is None
    assert handler._match_command("解绑深圳华强的缠论监测") is None
    assert handler._match_command("查看缠论监测") is None

    res = service.bind_target(101, "深圳华强")
    assert res["ok"] is True
    assert res["subscription"]["code"] == "sz.000062"
    assert res["subscription"]["pct_threshold"] == 3.0

    listed = service.list_targets(101)
    codes = {it["code"] for it in listed["items"]}
    assert {"sh.000001", "sz.399006", "sh.000688", "sz.000062"}.issubset(codes)

    unb = service.unbind_target(101, "深圳华强")
    assert unb["ok"] is True
    listed_after = service.list_targets(101)
    assert "sz.000062" not in {it["code"] for it in listed_after["items"]}

    # 幂等去重测试
    assert watch_store.record_alert_if_new(101, "sh.000001", "5m", "bsp_signal", "k1") is True
    assert watch_store.record_alert_if_new(101, "sh.000001", "5m", "bsp_signal", "k1") is False


def test_chan_watch_evaluate_all_four_events(monkeypatch):
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer

    class _MockTime:
        def __init__(self, s: str):
            self._s = s

        def __str__(self) -> str:
            return self._s

    klu_prev = SimpleNamespace(idx=10, close=100.0, low=99.0, high=101.0, time=_MockTime("2026-12-16 10:25:00"))
    klu_curr = SimpleNamespace(idx=11, close=103.5, low=100.0, high=103.8, time=_MockTime("2026-12-16 10:30:00"))

    from ChanAnalyse.Common.CEnum import MACD_ALGO

    def _metric_map(area: float, peak: float, dif: float):
        return {
            MACD_ALGO.FULL_AREA: area,
            MACD_ALGO.AREA: area,
            MACD_ALGO.PEAK: peak,
            MACD_ALGO.DIFF_PEAK: dif,
        }

    prev_metrics = _metric_map(12.0, 0.8, 0.6)
    curr_metrics = _metric_map(6.0, 0.4, 0.3)

    bi_prev_same = SimpleNamespace(
        is_down=lambda: False,
        is_sure=True,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_prev,
        get_begin_val=lambda: 98.5,
        get_end_val=lambda: 102.0,
        cal_macd_metric=lambda algo, is_reverse=False: prev_metrics.get(algo),
    )
    bi_mid = SimpleNamespace(
        is_down=lambda: True,
        is_sure=True,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_prev,
        get_begin_val=lambda: 102.0,
        get_end_val=lambda: 99.5,
    )
    bi_curr = SimpleNamespace(
        is_down=lambda: False,
        is_sure=True,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_curr,
        get_begin_val=lambda: 99.5,
        get_end_val=lambda: 103.5,
        cal_macd_metric=lambda algo, is_reverse=False: curr_metrics.get(algo),
    )

    bsp_pred = SimpleNamespace(
        type=[SimpleNamespace(value="3")],
        is_buy=True,
        klu=klu_curr,
        bi=bi_curr,
    )
    bs_lst = SimpleNamespace(
        last_sure_pos=9,  # 11 > 9 -> 预测/未确认买卖点
        getSortedBspList=lambda: [bsp_pred],
    )
    zs = SimpleNamespace(low=99.0, high=101.5)
    kl_list = SimpleNamespace(
        bs_point_lst=bs_lst,
        zs_list=[zs],
        bi_list=[bi_prev_same, bi_mid, bi_curr],
    )
    chan = SimpleNamespace(
        kl_datas={KL_TYPE.K_15M: kl_list},
        conf=SimpleNamespace(bs_point_conf=SimpleNamespace(b_conf=SimpleNamespace(divergence_rate=0.9, macd_algo="area"))),
    )

    events = analyzer.evaluate_events(
        code="sz.000062",
        name="深圳华强",
        target_type="stock",
        period="15m",
        klus=[klu_prev, klu_curr],
        chan=chan,
        prev_close=100.0,
        pct_threshold=3.0,
    )
    types = {ev["event_type"] for ev in events}
    assert types == {"pct_move", "bsp_signal", "zs_transition", "bi_divergence"}
    pct_events = [ev for ev in events if ev["event_type"] == "pct_move"]
    assert len(pct_events) == 1
    assert ":day:" in pct_events[0]["event_key"]
    for ev in events:
        combined = f"{ev.get('category_label', '')} {ev.get('title', '')} {ev.get('summary', '')}"
        assert "单K急涨" not in combined
        assert "单K急跌" not in combined
    bsp_ev = next(ev for ev in events if ev["event_type"] == "bsp_signal")
    assert "预测/未确认" in bsp_ev["title"]
    zs_ev = next(ev for ev in events if ev["event_type"] == "zs_transition")
    assert "向上突破离开" in zs_ev["title"]


def test_chan_watch_scheduler_windows():
    from WebAPI.chan_watch import scheduler

    scheduler._LAST_EXECUTED_SLOTS.clear()
    # 09:30 开盘未收盘，不触发
    assert scheduler.due_periods(datetime(2026, 12, 16, 9, 30, 10, tzinfo=_BJ), respect_slots=False) == []
    # 未满 settle 延迟（默认 35s）不提前触发，避免上游未收口
    assert scheduler.due_periods(datetime(2026, 12, 16, 9, 35, 10, tzinfo=_BJ), respect_slots=False) == []
    assert scheduler.due_periods(datetime(2026, 12, 16, 10, 30, 15, tzinfo=_BJ), respect_slots=False) == []
    # 09:35:40 首个 5m 收盘且已过 settle，仅触发 5m
    assert scheduler.due_periods(datetime(2026, 12, 16, 9, 35, 40, tzinfo=_BJ), respect_slots=False) == ["5m"]
    # 10:30:40 为首个 60m 收盘点，5m/15m/30m/60m 均触发
    assert scheduler.due_periods(datetime(2026, 12, 16, 10, 30, 40, tzinfo=_BJ), respect_slots=False) == [
        "5m",
        "15m",
        "30m",
        "60m",
    ]
    # 13:00 下午开盘未收盘，不触发
    assert scheduler.due_periods(datetime(2026, 12, 16, 13, 0, 40, tzinfo=_BJ), respect_slots=False) == []
    # 周末不触发
    assert scheduler.due_periods(datetime(2026, 12, 19, 10, 30, 40, tzinfo=_BJ), respect_slots=False) == []


def test_syncer_sync_target_period_writes_closed_bars(tmp_path, monkeypatch):
    from ChanAnalyse.Common.CEnum import DATA_FIELD, KL_TYPE
    from ChanAnalyse.DataAPI.KLineStore import KLineStore, str_to_ctime
    from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit
    from WebAPI.chan_watch import syncer

    db_file = str(tmp_path / "test_sync.duckdb")
    monkeypatch.setenv("MAIRUI_LICENCE", "dummy-lic")

    def _klu(tk: str, close: float) -> CKLine_Unit:
        return CKLine_Unit(
            {
                DATA_FIELD.FIELD_TIME: str_to_ctime(tk),
                DATA_FIELD.FIELD_OPEN: close - 0.1,
                DATA_FIELD.FIELD_HIGH: close + 0.2,
                DATA_FIELD.FIELD_LOW: close - 0.2,
                DATA_FIELD.FIELD_CLOSE: close,
                DATA_FIELD.FIELD_VOLUME: 100.0,
            }
        )

    class _FakeCMairui:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def get_kl_data(self):
            return [
                _klu("2026-12-16 09:30:00", 3600.0),  # 当日开盘点应被过滤
                _klu("2026-12-16 09:35:00", 3610.5),
                _klu("2026-12-16 09:40:00", 3615.0),
                _klu("2026-12-16 09:45:00", 3620.0),  # 超过 now(09:41) 应被过滤
            ]

    monkeypatch.setattr(syncer, "CMairui", _FakeCMairui)
    res = syncer.sync_target_period(
        "sh.000001",
        "5m",
        now=datetime(2026, 12, 16, 9, 41, 0, tzinfo=_BJ),
        db_path=db_file,
    )
    assert res["ok"] is True
    assert res["synced_rows"] == 2
    assert res["latest_time"] == "2026-12-16 09:40:00"

    with KLineStore(db_file, read_only=True) as store:
        df = store.query("sh.000001", KL_TYPE.K_5M.name, "NONE")
        assert list(df["time_key"]) == ["2026-12-16 09:35:00", "2026-12-16 09:40:00"]


def test_scheduler_run_once_syncs_before_computing(monkeypatch):
    from WebAPI.chan_watch import analyzer, scheduler, syncer, watch_store

    watch_store.clear_memory_store()
    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "_tables_ensured_key", None)
    monkeypatch.setattr(watch_store, "list_active_owner_ids", lambda: [1])
    monkeypatch.setattr(scheduler.notifier, "notify", lambda msg: [])

    call_order: list[tuple[str, str, str]] = []

    def fake_sync(code, period, *, now=None, db_path=None):
        call_order.append(("sync", code, period))
        return {"ok": True, "code": code, "period": period, "synced_rows": 3}

    def fake_load(code, period, target_type="stock", history_limit=240, now=None, *, fetch_live=True):
        call_order.append(("load", code, f"{period}:live={fetch_live}"))
        return [], None, "2026-12-16"

    monkeypatch.setattr(syncer, "sync_target_period", fake_sync)
    monkeypatch.setattr(analyzer, "load_intraday_klus", fake_load)

    res = scheduler.run_once(
        periods=["5m", "15m"],
        sync_kline=True,
        now=datetime(2026, 12, 16, 10, 15, 10, tzinfo=_BJ),
    )
    assert res["synced_jobs"] == 6
    assert res["synced_rows"] == 18
    # 每个标的+周期都必须先 sync 再 load，且 fetch_live=False 避免重复请求
    for i in range(0, len(call_order), 2):
        assert call_order[i][0] == "sync"
        assert call_order[i + 1][0] == "load"
        assert call_order[i][1] == call_order[i + 1][1]
        assert "live=False" in call_order[i + 1][2]


def test_build_eod_rest_ingest_config(monkeypatch):
    import json
    import os
    from WebAPI.chan_watch import syncer

    monkeypatch.setenv("MAIRUI_LICENCE", "dummy-lic")
    path, stats = syncer.build_eod_rest_ingest_config(
        {"sh.000001", "sz.000062"},
        db_path="Data/kl_store.duckdb",
        all_codes=["sh.000001", "sz.000062", "sh.600000"],
    )
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    finally:
        if os.path.exists(path):
            os.unlink(path)

    assert stats == {"total_codes": 3, "rest_codes": 1, "monitored_codes": 2}
    by_code: dict[str, list[list[str]]] = {}
    for entry in cfg["stocks"]:
        by_code.setdefault(entry["code"], []).append(entry["kl_types"])
    # 未监测个股 sh.600000 同步全部日周月 + 全部分钟级
    assert ["K_DAY", "K_WEEK", "K_MON"] in by_code["sh.600000"]
    assert ["K_5M", "K_15M", "K_30M", "K_60M"] in by_code["sh.600000"]
    # 盘中已同步 5m/15m/30m/60m 的标的不重复刷分钟线，仅补日周月
    assert by_code["sh.000001"] == [["K_DAY", "K_WEEK", "K_MON"]]


def test_eod_rest_sync_gating(monkeypatch):
    from WebAPI.chan_watch import scheduler, syncer, watch_store
    from WebAPI.tasks import eod, task_manager, task_store

    monkeypatch.setattr(scheduler, "CHAN_WATCH_EOD_REST_ENABLED", True)
    monkeypatch.setattr(scheduler, "CHAN_WATCH_EOD_REST_AT", "15:45")
    monkeypatch.setattr(scheduler, "_LAST_EOD_REST_DATE", None)

    assert scheduler.is_eod_rest_due(datetime(2026, 12, 16, 15, 30, 0, tzinfo=_BJ)) is False
    assert scheduler.is_eod_rest_due(datetime(2026, 12, 16, 15, 45, 0, tzinfo=_BJ)) is True
    assert scheduler.is_eod_rest_due(datetime(2026, 12, 19, 16, 0, 0, tzinfo=_BJ)) is False

    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "list_active_owner_ids", lambda: [1])
    monkeypatch.setattr(watch_store, "list_subscriptions", lambda **kw: [{"code": "sh.000001"}])
    monkeypatch.setattr(eod, "_has_succeeded_on_date", lambda kind, d: False)
    monkeypatch.setattr(task_store, "list_runs", lambda kind, status, limit: [])

    recorded: list[str] = []
    monkeypatch.setattr(syncer, "run_eod_rest_kl_ingest", lambda rid, monitored_codes=None: {"ok": True})
    monkeypatch.setattr(
        task_manager,
        "record",
        lambda kind, fn, params=None: recorded.append(kind) or {"kind": kind, "status": "succeeded"},
    )

    dt_after = datetime(2026, 12, 16, 15, 46, 0, tzinfo=_BJ)
    first = scheduler.run_eod_rest_sync_if_due(dt_after)
    second = scheduler.run_eod_rest_sync_if_due(dt_after)
    assert first["ran"] is True
    assert recorded == ["kl_ingest_eod_rest"]
    assert second["ran"] is False
    assert second["reason"] == "not_due"


def test_wecom_natural_monitoring_commands_and_llm_unconfigured_feedback(monkeypatch):
    from WebAPI import llm_client
    from WebAPI.agents import runner
    from WebAPI.agents.registry import AGENTS
    from WebAPI.wecom import handler

    # 所有文本指令不再走快捷正则，统一直达大模型智能体
    for txt in (
        "帮助",
        "新话题",
        "自选 加 000001",
        "监控 泰嘉股份",
        "监测 泰嘉股份",
        "把泰嘉股份加入监控",
        "泰嘉股份加入监测",
        "绑定泰嘉股份的缠论监测",
        "取消监控 泰嘉股份",
        "移出监测 泰嘉股份",
        "把泰嘉股份取消监控",
        "查看监测",
        "查看监控",
        "监测列表",
        "查看缠论监测",
        "监测 泰嘉股份 判断其是否存在背离情况",
        "现在监控哪些票",
    ):
        assert handler._match_command(txt) is None

    # 大模型未激活/未配置时给出明确操作提示
    def boom_stream(*args, **kwargs):
        raise llm_client.LLMError("LLM 未配置")

    monkeypatch.setattr(runner.llm_client, "chat_stream", boom_stream)
    res = runner.run_agent(AGENTS["fallback"], [{"role": "user", "content": "hi"}], "viewer", lambda d: None, timeout=5)
    assert res.status == "error"
    assert res.content == runner.LLM_UNCONFIGURED_TEXT
    assert "LLM" in res.content and "系统设置" in res.content


def test_scheduler_consolidates_same_timestamp_and_multiperiod_resonance(monkeypatch):
    from WebAPI.chan_watch import analyzer, scheduler, watch_store
    from WebAPI.disclaimer import assert_no_forbidden

    watch_store.clear_memory_store()
    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "_tables_ensured_key", None)
    monkeypatch.setattr(watch_store, "list_active_owner_ids", lambda: [1])

    watch_store.ensure_default_indices(1)
    watch_store.upsert_subscription(1, "sz.002843", name="泰嘉股份", target_type="stock")

    sent_msgs: list = []
    monkeypatch.setattr(scheduler.notifier, "notify", lambda msg: sent_msgs.append(msg) or [])
    monkeypatch.setattr(
        analyzer,
        "load_intraday_klus",
        lambda code, period, target_type="stock", history_limit=240, now=None, *, fetch_live=True: (
            [SimpleNamespace(close=10.0, time="2026-12-16 10:00:00")],
            10.0,
            "2026-12-16",
        ),
    )
    monkeypatch.setattr(analyzer, "run_chan_in_memory", lambda code, period, klus: object())

    def fake_evaluate(code, name, target_type, period, klus, chan, prev_close=None, pct_threshold=None):
        if code == "sh.000001" and period in ("5m", "15m", "30m"):
            # 模拟 10:00 上证指数在 5m/15m/30m 同向看空共振：5m 顶背驰 + 15m 卖点 + 30m 跌破中枢
            if period == "5m":
                return [
                    {
                        "event_type": "bi_divergence",
                        "event_key": f"ev:{code}:{period}:div",
                        "bar_time": "2026-12-16 10:00:00",
                        "period": period,
                        "direction": "bear",
                        "category_label": "顶背驰",
                        "detail": "当前向上笔较前同向笔出现顶背驰",
                        "title": "t",
                        "summary": "s",
                    }
                ]
            if period == "15m":
                return [
                    {
                        "event_type": "bsp_signal",
                        "event_key": f"ev:{code}:{period}:sell",
                        "bar_time": "2026-12-16 10:00:00",
                        "period": period,
                        "direction": "bear",
                        "category_label": "缠论卖点·二卖(已确认)",
                        "detail": "触发已确认二卖信号",
                        "title": "t",
                        "summary": "s",
                    }
                ]
            return [
                {
                    "event_type": "zs_transition",
                    "event_key": f"ev:{code}:{period}:zs",
                    "bar_time": "2026-12-16 10:00:00",
                    "period": period,
                    "direction": "bear",
                    "category_label": "向下跌破离开中枢",
                    "detail": "向下跌破最近中枢 [3620.00, 3630.00]",
                    "title": "t",
                    "summary": "s",
                }
            ]
        if code == "sh.000688" and period == "5m":
            return [
                {
                    "event_type": "bi_divergence",
                    "event_key": f"ev:{code}:{period}:div",
                    "bar_time": "2026-12-16 10:00:00",
                    "period": period,
                    "direction": "bull",
                    "category_label": "底背驰",
                    "detail": "出现底背驰观察",
                    "title": "t",
                    "summary": "s",
                }
            ]
        if code == "sz.002843" and period == "5m":
            return [
                {
                    "event_type": "pct_move",
                    "event_key": f"ev:{code}:{period}:pct",
                    "bar_time": "2026-12-16 10:00:00",
                    "period": period,
                    "direction": "bull",
                    "category_label": "涨幅异动(≥3.0%)",
                    "detail": "日内上涨 3.50%",
                    "title": "t",
                    "summary": "s",
                }
            ]
        return []

    monkeypatch.setattr(analyzer, "evaluate_events", fake_evaluate)

    res = scheduler.run_once(
        periods=["5m", "15m", "30m"],
        sync_kline=False,
        now=datetime(2026, 12, 16, 10, 0, 10, tzinfo=_BJ),
    )
    # 5 条预警事件横跨 2 个指数 + 1 只个股及 5m/15m/30m 三个周期 -> 合并为 1 条企业微信消息
    assert res["events"] == 5
    assert res["messages_sent"] == 1
    assert len(sent_msgs) == 1

    msg = sent_msgs[0]
    body = msg.body
    assert_no_forbidden(msg.title + "\n" + body)
    assert "🏛️ 指数监测" in body
    assert "📈 个股监测" in body
    assert "**类型**：指数" in body
    assert "**类型**：个股" in body
    assert "**名称**：上证指数" in body
    assert "**名称**：泰嘉股份" in body
    assert "**时间**：" in body
    assert "**预警类型**：" in body
    assert "**预警正文**：" in body
    assert "<font color=\"info\">" in body
    assert "<font color=\"warning\">" in body
    assert "🔥 **共振强调**" in body
    assert "5m/15m/30m多周期看空共振" in body
    # 同向共振信号正文加粗强调
    assert "**当前向上笔较前同向笔出现顶背驰**" in body
    assert "**触发已确认二卖信号**" in body
    assert "**向下跌破最近中枢 [3620.00, 3630.00]**" in body


def _make_mock_chan_bundle(
    kl_type,
    *,
    prev_close_val: float,
    curr_close_val: float,
    is_down_bi: bool = False,
    last_sure_pos: int = 9,
):
    class _T:
        def __init__(self, s: str):
            self._s = s

        def __str__(self) -> str:
            return self._s

    klu_prev = SimpleNamespace(
        idx=10,
        close=prev_close_val,
        low=prev_close_val - 0.1,
        high=prev_close_val + 0.1,
        time=_T("2026-12-17 10:15:00"),
    )
    klu_curr = SimpleNamespace(
        idx=11,
        close=curr_close_val,
        low=curr_close_val - 0.1,
        high=curr_close_val + 0.1,
        time=_T("2026-12-17 10:20:00"),
    )
    from ChanAnalyse.Common.CEnum import MACD_ALGO

    if is_down_bi:
        prev_metrics = {MACD_ALGO.FULL_AREA: 12.0, MACD_ALGO.AREA: 12.0, MACD_ALGO.PEAK: 0.8, MACD_ALGO.DIFF_PEAK: -0.8}
        curr_metrics = {MACD_ALGO.FULL_AREA: 5.0, MACD_ALGO.AREA: 5.0, MACD_ALGO.PEAK: 0.4, MACD_ALGO.DIFF_PEAK: -0.3}
        prev_begin = prev_close_val + 1.0
        curr_begin = prev_close_val + 0.5
    else:
        prev_metrics = {MACD_ALGO.FULL_AREA: 12.0, MACD_ALGO.AREA: 12.0, MACD_ALGO.PEAK: 0.8, MACD_ALGO.DIFF_PEAK: 0.8}
        curr_metrics = {MACD_ALGO.FULL_AREA: 5.0, MACD_ALGO.AREA: 5.0, MACD_ALGO.PEAK: 0.4, MACD_ALGO.DIFF_PEAK: 0.3}
        prev_begin = prev_close_val - 1.0
        curr_begin = prev_close_val - 0.5

    bi_prev = SimpleNamespace(
        is_down=lambda: is_down_bi,
        is_sure=True,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_prev,
        get_begin_val=lambda: prev_begin,
        get_end_val=lambda: prev_close_val,
        cal_macd_metric=lambda algo, is_reverse=False: prev_metrics.get(algo),
    )
    bi_mid = SimpleNamespace(
        is_down=lambda: not is_down_bi,
        is_sure=True,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_prev,
        get_begin_val=lambda: prev_close_val,
        get_end_val=lambda: curr_begin,
    )
    bi_curr = SimpleNamespace(
        is_down=lambda: is_down_bi,
        is_sure=True,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_curr,
        get_begin_val=lambda: curr_begin,
        get_end_val=lambda: curr_close_val,
        cal_macd_metric=lambda algo, is_reverse=False: curr_metrics.get(algo),
    )
    bsp_sure_pt = SimpleNamespace(
        type=[SimpleNamespace(value="2")],
        is_buy=True,
        klu=klu_prev,
        bi=bi_prev,  # bi_prev end_idx=10 <= last_sure_pos=10 -> 已确认
    )
    bsp_pred_pt = SimpleNamespace(
        type=[SimpleNamespace(value="3")],
        is_buy=False,
        klu=klu_curr,  # idx=11 > last_sure_pos -> 预测/未确认
        bi=bi_curr,
    )
    bs_lst = SimpleNamespace(
        last_sure_pos=last_sure_pos,
        getSortedBspList=lambda: [bsp_sure_pt, bsp_pred_pt],
    )
    zs = SimpleNamespace(low=prev_close_val - 0.5, high=prev_close_val + 0.5)
    kl_list = SimpleNamespace(
        bs_point_lst=bs_lst,
        zs_list=[zs],
        bi_list=[bi_prev, bi_mid, bi_curr],
    )
    chan = SimpleNamespace(
        kl_datas={kl_type: kl_list},
        conf=SimpleNamespace(
            bs_point_conf=SimpleNamespace(
                b_conf=SimpleNamespace(divergence_rate=0.9, macd_algo="area")
            )
        ),
    )
    return [klu_prev, klu_curr], chan, bs_lst, bsp_sure_pt


def test_chan_watch_5m_only_predictive_bsp():
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer

    klus, chan, bs_lst, bsp_sure_pt = _make_mock_chan_bundle(
        KL_TYPE.K_5M,
        prev_close_val=10.0,
        curr_close_val=10.6,
        last_sure_pos=10,
    )
    # 5m 同时存在涨跌幅(6%)、中枢突破、背驰、已确认买点、预测卖点 -> 只允许推预测卖点
    events = analyzer.evaluate_events(
        code="sz.002843",
        name="泰嘉股份",
        target_type="stock",
        period="5m",
        klus=klus,
        chan=chan,
        prev_close=10.0,
        pct_threshold=3.0,
    )
    assert len(events) == 1
    assert events[0]["event_type"] == "bsp_signal"
    assert "预测/未确认" in events[0]["title"]

    # 当只有已确认买卖点 + 背驰 + 中枢 + 涨跌幅时，5m 必须返回空
    bs_lst.getSortedBspList = lambda: [bsp_sure_pt]
    events_empty = analyzer.evaluate_events(
        code="sz.002843",
        name="泰嘉股份",
        target_type="stock",
        period="5m",
        klus=klus,
        chan=chan,
        prev_close=10.0,
        pct_threshold=3.0,
    )
    assert events_empty == []


def test_chan_watch_limit_up_down_skips_divergence():
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer

    # 1) 主板个股涨停 (+10%: 10.00 -> 11.00)，15m/30m 跳过背驰
    klus_up, chan_up, _, _ = _make_mock_chan_bundle(
        KL_TYPE.K_15M, prev_close_val=10.4, curr_close_val=11.0, is_down_bi=False
    )
    evs_up = analyzer.evaluate_events(
        code="sz.002843",
        name="泰嘉股份",
        target_type="stock",
        period="15m",
        klus=klus_up,
        chan=chan_up,
        prev_close=10.0,
        pct_threshold=3.0,
    )
    assert "bi_divergence" not in {e["event_type"] for e in evs_up}

    # 2) 主板个股跌停 (-10%: 10.00 -> 9.00)，30m 跳过背驰
    klus_dn, chan_dn, _, _ = _make_mock_chan_bundle(
        KL_TYPE.K_30M, prev_close_val=9.5, curr_close_val=9.0, is_down_bi=True
    )
    evs_dn = analyzer.evaluate_events(
        code="sz.002843",
        name="泰嘉股份",
        target_type="stock",
        period="30m",
        klus=klus_dn,
        chan=chan_dn,
        prev_close=10.0,
        pct_threshold=3.0,
    )
    assert "bi_divergence" not in {e["event_type"] for e in evs_dn}

    # 3) 创业板 20% 个股在 +10% (11.00) 尚未涨停 -> 正常出背驰；到 +20% (12.00) 涨停 -> 跳过背驰
    klus_cyb_10, chan_cyb_10, _, _ = _make_mock_chan_bundle(
        KL_TYPE.K_15M, prev_close_val=10.4, curr_close_val=11.0, is_down_bi=False
    )
    evs_cyb_10 = analyzer.evaluate_events(
        code="sz.300750",
        name="宁德时代",
        target_type="stock",
        period="15m",
        klus=klus_cyb_10,
        chan=chan_cyb_10,
        prev_close=10.0,
        pct_threshold=3.0,
    )
    assert "bi_divergence" in {e["event_type"] for e in evs_cyb_10}

    klus_cyb_20, chan_cyb_20, _, _ = _make_mock_chan_bundle(
        KL_TYPE.K_15M, prev_close_val=11.2, curr_close_val=12.0, is_down_bi=False
    )
    evs_cyb_20 = analyzer.evaluate_events(
        code="sz.300750",
        name="宁德时代",
        target_type="stock",
        period="15m",
        klus=klus_cyb_20,
        chan=chan_cyb_20,
        prev_close=10.0,
        pct_threshold=3.0,
    )
    assert "bi_divergence" not in {e["event_type"] for e in evs_cyb_20}

    # 4) 指数不受涨跌停拦截，15m 正常触发背驰
    klus_idx, chan_idx, _, _ = _make_mock_chan_bundle(
        KL_TYPE.K_15M, prev_close_val=10.4, curr_close_val=11.0, is_down_bi=False
    )
    evs_idx = analyzer.evaluate_events(
        code="sh.000001",
        name="上证指数",
        target_type="index",
        period="15m",
        klus=klus_idx,
        chan=chan_idx,
        prev_close=10.0,
        pct_threshold=1.0,
    )
    assert "bi_divergence" in {e["event_type"] for e in evs_idx}


def test_batch_bind_unbind_targets_and_wecom_commands(monkeypatch):
    from WebAPI.chan_watch import service, watch_store
    from WebAPI.wecom import handler

    tokens = service.split_targets("浙大网新，华胜天成，泰嘉股份，九安医疗， 每日互动")
    assert tokens == ["浙大网新", "华胜天成", "泰嘉股份", "九安医疗", "每日互动"]

    watch_store.clear_memory_store()
    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "_tables_ensured_key", None)
    stock_map = {
        "浙大网新": {"code": "sh.600797", "name": "浙大网新"},
        "华胜天成": {"code": "sh.600410", "name": "华胜天成"},
        "泰嘉股份": {"code": "sz.002843", "name": "泰嘉股份"},
        "九安医疗": {"code": "sz.002432", "name": "九安医疗"},
        "每日互动": {"code": "sz.300766", "name": "每日互动"},
    }
    monkeypatch.setattr(
        service.stock_store,
        "list_stocks",
        lambda q="", page=1, page_size=10: {
            "items": [stock_map[q]] if q in stock_map else []
        },
    )

    # 快捷命令正则已停用，所有文本一律交给大模型工具管线
    assert handler._match_command("绑定 浙大网新，华胜天成，泰嘉股份，九安医疗， 每日互动 缠论监测") is None
    assert handler._match_command("监控 浙大网新，华胜天成") is None
    assert handler._match_command("把浙大网新、泰嘉股份加入监控") is None
    assert handler._match_command("取消监控 浙大网新，泰嘉股份") is None
    assert handler._match_command("监测 泰嘉股份 判断其是否存在背离情况") is None
    assert handler._match_command("现在监控哪些票") is None

    res = service.bind_targets(1, "浙大网新，华胜天成，泰嘉股份，九安医疗， 每日互动，不存在股票")
    assert res["ok"] is True
    assert len(res["succeeded"]) == 5
    assert [s["code"] for s in res["succeeded"]] == [
        "sh.600797",
        "sh.600410",
        "sz.002843",
        "sz.002432",
        "sz.300766",
    ]
    assert len(res["failed"]) == 1 and res["failed"][0]["query"] == "不存在股票"

    unb = service.unbind_targets(1, "浙大网新，泰嘉股份")
    assert unb["ok"] is True
    assert [s["code"] for s in unb["succeeded"]] == ["sh.600797", "sz.002843"]
    assert unb["failed"] == []


def test_format_bsp_types_all_enum_values():
    from ChanAnalyse.Common.CEnum import BSP_TYPE
    from WebAPI.chan_watch import analyzer

    expected_buy = {
        BSP_TYPE.T1: ("一买", "1B"),
        BSP_TYPE.T1P: ("盘整一买", "PZ-B"),
        BSP_TYPE.T2: ("二买", "2B"),
        BSP_TYPE.T2S: ("类二买", "L2B"),
        BSP_TYPE.T3A: ("三买(后)", "3B(后)"),
        BSP_TYPE.T3B: ("三买(内)", "3B(内)"),
    }
    expected_sell = {
        BSP_TYPE.T1: ("一卖", "1S"),
        BSP_TYPE.T1P: ("盘整一卖", "PZ-S"),
        BSP_TYPE.T2: ("二卖", "2S"),
        BSP_TYPE.T2S: ("类二卖", "L2S"),
        BSP_TYPE.T3A: ("三卖(后)", "3S(后)"),
        BSP_TYPE.T3B: ("三卖(内)", "3S(内)"),
    }
    for bsp_t, (cn, code) in expected_buy.items():
        bsp = SimpleNamespace(type=[bsp_t], is_buy=True)
        assert analyzer._format_bsp_types(bsp) == cn
        assert analyzer._format_bsp_codes(bsp) == code
    for bsp_t, (cn, code) in expected_sell.items():
        bsp = SimpleNamespace(type=[bsp_t], is_buy=False)
        assert analyzer._format_bsp_types(bsp) == cn
        assert analyzer._format_bsp_codes(bsp) == code


def test_evaluate_events_includes_entry_and_score(monkeypatch):
    from ChanAnalyse.Common.CEnum import BSP_TYPE, KL_TYPE
    from WebAPI.chan_watch import analyzer, scheduler
    from WebAPI.disclaimer import assert_no_forbidden

    class _T:
        def __init__(self, s: str):
            self._s = s

        def __str__(self) -> str:
            return self._s

    klu_prev = SimpleNamespace(idx=10, close=1337.83, low=1336.15, high=1345.07, time=_T("2026/12/17 11:30"))
    klu_curr = SimpleNamespace(idx=11, close=1354.13, low=1334.18, high=1354.25, time=_T("2026/12/17 13:30"))

    bi_curr = SimpleNamespace(
        is_down=lambda: True,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_curr,
        get_end_val=lambda: 1334.18,
    )

    class _Feat:
        def __init__(self, d):
            self._d = d

        def items(self):
            return self._d.items()

    bsp_with_entry = SimpleNamespace(
        type=[BSP_TYPE.T2S],
        is_buy=True,
        klu=klu_curr,
        bi=bi_curr,
        features=_Feat({"entry_hit": True, "entry_method": "qjt", "entry_level": 1}),
    )
    bsp_no_entry = SimpleNamespace(
        type=[BSP_TYPE.T2S],
        is_buy=True,
        klu=klu_curr,
        bi=bi_curr,
        features=_Feat({"entry_hit": False}),
    )
    bs_lst = SimpleNamespace(
        last_sure_pos=9,
        config=None,
        getSortedBspList=lambda: [bsp_with_entry],
    )
    kl_list = SimpleNamespace(bs_point_lst=bs_lst, zs_list=[], bi_list=[])
    chan = SimpleNamespace(kl_datas={KL_TYPE.K_30M: kl_list}, conf=None)
    sub_bs_lst = SimpleNamespace(getSortedBspList=lambda: [])
    sub_kl = SimpleNamespace(bs_point_lst=sub_bs_lst)
    sub_chan = SimpleNamespace(kl_datas={KL_TYPE.K_5M: sub_kl})

    attached = []
    bs_lst.attach_sub_bspoint_and_annotate = lambda sub: attached.append(sub)
    monkeypatch.setattr(analyzer, "cal_ladder", lambda *a, **kw: "S1|C0|K3|T3")
    monkeypatch.setattr(
        analyzer,
        "grade_from_feature",
        lambda feats, ladder, is_buy, is_sure: {"score": 41, "grade": "一般"},
    )

    evs_hit = analyzer.evaluate_events(
        code="sh.000688",
        name="科创50",
        target_type="index",
        period="30m",
        klus=[klu_prev, klu_curr],
        chan=chan,
        pct_threshold=5.0,
        sub_chan=sub_chan,
        sub_kl_type=KL_TYPE.K_5M,
    )
    assert attached == [sub_bs_lst]
    assert len(evs_hit) == 1
    ev1 = evs_hit[0]
    assert ev1["entry"] is True
    assert ev1["entry_method"] == "qjt"
    assert ev1["score"] == 41
    assert "类二买[L2B]·介" in ev1["category_label"]
    assert "41分" in ev1["category_label"]
    assert "二卖" not in ev1["category_label"]
    assert "区间套「介」：有（区间套递归）" in ev1["detail"]
    assert "评分 41分（一般）" in ev1["detail"]

    bs_lst.getSortedBspList = lambda: [bsp_no_entry]
    evs_miss = analyzer.evaluate_events(
        code="sh.000688",
        name="科创50",
        target_type="index",
        period="30m",
        klus=[klu_prev, klu_curr],
        chan=chan,
        pct_threshold=5.0,
    )
    assert len(evs_miss) == 1
    ev2 = evs_miss[0]
    assert ev2["entry"] is False
    assert "·介" not in ev2["category_label"]
    assert "类二买[L2B]" in ev2["category_label"]
    assert "41分" in ev2["category_label"]
    assert "区间套「介」：无" in ev2["detail"]

    _, chunks = scheduler._format_consolidated_alerts(
        datetime(2026, 12, 17, 13, 30, 40, tzinfo=_BJ),
        ["30m"],
        [{"code": "sh.000688", "name": "科创50", "target_type": "index", "events": evs_hit}],
    )
    assert len(chunks) == 1
    assert_no_forbidden(chunks[0]["title"] + "\n" + chunks[0]["body"])


def test_syncer_retries_once_when_expected_bar_not_ready(tmp_path, monkeypatch):
    from ChanAnalyse.Common.CEnum import DATA_FIELD
    from ChanAnalyse.DataAPI.KLineStore import str_to_ctime
    from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit
    from WebAPI.chan_watch import syncer

    db_file = str(tmp_path / "test_retry_sync.duckdb")
    monkeypatch.setenv("MAIRUI_LICENCE", "dummy-lic")
    monkeypatch.setattr(syncer, "CHAN_WATCH_SYNC_RETRY_SECONDS", 0.01)

    def _klu(tk: str, close: float) -> CKLine_Unit:
        return CKLine_Unit(
            {
                DATA_FIELD.FIELD_TIME: str_to_ctime(tk),
                DATA_FIELD.FIELD_OPEN: close - 1.0,
                DATA_FIELD.FIELD_HIGH: close + 2.0,
                DATA_FIELD.FIELD_LOW: close - 2.0,
                DATA_FIELD.FIELD_CLOSE: close,
                DATA_FIELD.FIELD_VOLUME: 100.0,
            }
        )

    calls = {"n": 0}

    class _DelayedCMairui:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def get_kl_data(self):
            calls["n"] += 1
            if calls["n"] == 1:
                return [_klu("2026-12-17 11:30:00", 1337.83)]
            return [
                _klu("2026-12-17 11:30:00", 1337.83),
                _klu("2026-12-17 13:30:00", 1354.13),
            ]

    monkeypatch.setattr(syncer, "CMairui", _DelayedCMairui)
    res = syncer.sync_target_period(
        "sh.000688",
        "30m",
        now=datetime(2026, 12, 17, 13, 30, 40, tzinfo=_BJ),
        db_path=db_file,
    )
    assert calls["n"] == 2
    assert res["ok"] is True
    assert res["is_fresh"] is True
    assert res["expected_time"] == "2026-12-17 13:30:00"
    assert res["latest_time"] == "2026-12-17 13:30:00"


def test_scheduler_defers_stale_bar_and_wires_sub_chan(monkeypatch):
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer, scheduler, syncer, watch_store

    watch_store.clear_memory_store()
    scheduler._LAST_EXECUTED_SLOTS.clear()
    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "_tables_ensured_key", None)
    monkeypatch.setattr(watch_store, "list_active_owner_ids", lambda: [1])
    monkeypatch.setattr(
        watch_store,
        "list_subscriptions",
        lambda user_id=None, enabled_only=True: [
            {
                "user_id": 1,
                "code": "sh.000688",
                "name": "科创50",
                "target_type": "index",
                "pct_threshold": 1.0,
                "periods": ["30m"],
            }
        ],
    )
    monkeypatch.setattr(syncer, "sync_target_period", lambda code, period, now=None: {"ok": True, "synced_rows": 0})

    sent_msgs: list = []
    monkeypatch.setattr(scheduler.notifier, "notify", lambda msg: sent_msgs.append(msg) or [])

    class _T:
        def __init__(self, s: str):
            self._s = s

        def __str__(self) -> str:
            return self._s

    # 1) 13:30:40 时若仍只有 11:30 过期 K 线，应跳过计算且不锁定 13:30 slot
    monkeypatch.setattr(
        analyzer,
        "load_intraday_klus",
        lambda code, period, target_type="stock", history_limit=None, now=None, *, fetch_live=True: (
            [SimpleNamespace(close=1337.83, time=_T("2026/12/17 11:30"))],
            1330.0,
            "2026-12-17",
        ),
    )
    monkeypatch.setattr(analyzer, "run_chan_in_memory", lambda code, period, klus: SimpleNamespace(tag=period))
    called_eval = []
    monkeypatch.setattr(
        analyzer,
        "evaluate_events",
        lambda **kw: called_eval.append(kw) or [],
    )

    res_stale = scheduler.run_once(
        periods=["30m"],
        sync_kline=True,
        now=datetime(2026, 12, 17, 13, 30, 40, tzinfo=_BJ),
    )
    assert res_stale["events"] == 0
    assert called_eval == []
    assert "30m" not in scheduler._LAST_EXECUTED_SLOTS

    # 2) 当 13:30 K 线就绪后，run_once 应执行评估并透传 5m sub_chan，同时锁定 slot
    def fresh_load(code, period, target_type="stock", history_limit=None, now=None, *, fetch_live=True):
        return (
            [SimpleNamespace(close=1354.13, time=_T("2026/12/17 13:30"))],
            1330.0,
            "2026-12-17",
        )

    monkeypatch.setattr(analyzer, "load_intraday_klus", fresh_load)
    res_fresh = scheduler.run_once(
        periods=["30m"],
        sync_kline=True,
        now=datetime(2026, 12, 17, 13, 31, 10, tzinfo=_BJ),
    )
    assert len(called_eval) == 1
    assert called_eval[0]["period"] == "30m"
    assert called_eval[0]["sub_kl_type"] == KL_TYPE.K_5M
    assert called_eval[0]["sub_chan"].tag == "5m"
    assert scheduler._LAST_EXECUTED_SLOTS.get("30m") == "2026-12-17 13:30"
    assert res_fresh["events"] == 0


def test_market_open_and_alert_engine_include_entry_and_score():
    from WebAPI.alerts import alert_engine
    from WebAPI.wecom.pushers.market_open import _render_bsp

    rendered = _render_bsp(
        [
            {
                "code": "sh.000688",
                "name": "科创50",
                "kl_type": "30m",
                "bsp_type": "L2B",
                "entry_point": True,
                "entry_method": "qjt",
                "grade_score": 41,
            },
            {
                "code": "sz.000001",
                "name": "平安银行",
                "kl_type": "D",
                "bsp_type": "1B",
                "entry_point": False,
                "entry_method": None,
                "grade_score": 65,
            },
        ]
    )
    assert rendered is not None
    assert "L2B·介（区间套递归｜评分 41分 · 待确认）" in rendered
    assert "1B（无「介」｜评分 65分 · 待确认）" in rendered

    r_hit = alert_engine._event_reason(
        "bsp",
        {
            "type": "L2B",
            "grade_score": 41,
            "payload": {"entry_point": True, "entry_method": "qjt"},
        },
    )
    assert "L2B·介" in r_hit
    assert "41分" in r_hit
    assert "区间套递归" in r_hit

    r_miss = alert_engine._event_reason(
        "bsp",
        {
            "type": "L2B",
            "grade_score": 41,
            "payload": {"entry_point": False},
        },
    )
    assert "41分" in r_miss
    assert "区间套「介」：无" in r_miss


def test_evaluate_events_bsp_score_and_entry_fields(monkeypatch):
    from ChanAnalyse.Common.CEnum import BSP_TYPE, KL_TYPE
    from WebAPI.chan_watch import analyzer

    class _T:
        def __init__(self, s: str):
            self._s = s

        def __str__(self) -> str:
            return self._s

    klu_prev = SimpleNamespace(idx=10, close=10.0, low=9.9, high=10.1, time=_T("2026-12-17 13:00:00"))
    klu_curr = SimpleNamespace(idx=11, close=10.2, low=10.0, high=10.3, time=_T("2026-12-17 13:30:00"))
    bi_prev = SimpleNamespace(is_down=lambda: True, get_begin_klu=lambda: klu_prev, get_end_klu=lambda: klu_prev, get_end_val=lambda: 10.0)
    bi_curr = SimpleNamespace(is_down=lambda: True, get_begin_klu=lambda: klu_prev, get_end_klu=lambda: klu_curr, get_end_val=lambda: 10.2)

    bsp_hit = SimpleNamespace(
        type=[BSP_TYPE.T2S],
        is_buy=True,
        klu=klu_curr,
        bi=bi_curr,
        features={"entry_hit": True, "entry_method": "qjt", "entry_level": 1},
    )
    bsp_miss = SimpleNamespace(
        type=[BSP_TYPE.T2S],
        is_buy=True,
        klu=klu_curr,
        bi=bi_curr,
        features={"entry_hit": False},
    )
    bs_lst = SimpleNamespace(
        last_sure_pos=9,
        config=None,
        getSortedBspList=lambda: [bsp_hit, bsp_miss],
    )
    kl_list = SimpleNamespace(
        bs_point_lst=bs_lst,
        zs_list=[],
        bi_list=[bi_prev, bi_curr],
    )
    chan = SimpleNamespace(kl_datas={KL_TYPE.K_30M: kl_list}, conf=None)

    monkeypatch.setattr(analyzer, "cal_ladder", lambda *a, **kw: "C0|K3|T3")
    monkeypatch.setattr(
        analyzer,
        "grade_from_feature",
        lambda feats, ladder, is_buy, is_sure: {"score": 41, "grade": "一般"},
    )

    events = analyzer.evaluate_events(
        code="sh.000688",
        name="科创50",
        target_type="index",
        period="30m",
        klus=[klu_prev, klu_curr],
        chan=chan,
        prev_close=10.1,
        pct_threshold=3.0,
    )
    bsp_events = [ev for ev in events if ev["event_type"] == "bsp_signal"]
    assert len(bsp_events) == 2

    ev_hit, ev_miss = bsp_events
    assert ev_hit["score"] == 41
    assert ev_hit["grade"] == "一般"
    assert ev_hit["entry"] is True
    assert ev_hit["entry_method"] == "qjt"
    assert "类二买[L2B]·介" in ev_hit["category_label"]
    assert "41分" in ev_hit["category_label"]
    assert "评分 41分（一般）" in ev_hit["detail"]
    assert "区间套「介」：有（区间套递归）" in ev_hit["detail"]

    assert ev_miss["entry"] is False
    assert "·介" not in ev_miss["category_label"]
    assert "评分 41分（一般）" in ev_miss["detail"]
    assert "区间套「介」：无" in ev_miss["detail"]


def test_wecom_always_routes_to_llm_and_binds_all_skills_tools(monkeypatch):
    import asyncio
    from WebAPI.agents import context, runner
    from WebAPI.agents.registry import AGENTS, SKILL_ACCESSIBLE_TOOLS
    from WebAPI.chan_watch import service, watch_store
    from WebAPI.wecom import handler

    # 1) 验证所有 agent 在 enable_skills=True 时均绑定全部 31 个工具（超级管理员工具仅对授权者暴露）与全部 4 个 SKILL
    assert len(SKILL_ACCESSIBLE_TOOLS) == 31
    for key, spec in AGENTS.items():
        allowed_super = set(
            runner._allowed_tool_names(spec, enable_skills=True, is_super_admin=True)
        )
        assert set(SKILL_ACCESSIBLE_TOOLS).issubset(allowed_super), f"{key} 缺少全量工具"
        allowed = set(runner._allowed_tool_names(spec, enable_skills=True))
        assert not (allowed & set(runner.SUPER_ADMIN_TOOLS)), f"{key} 泄漏超级管理员工具"
        assert (set(SKILL_ACCESSIBLE_TOOLS) - set(runner.SUPER_ADMIN_TOOLS)).issubset(allowed)
        msgs = context.build_messages(
            {}, [], "hi", spec, "2026-12-17", "viewer", include_skills=True
        )
        sys_txt = msgs[0]["content"]
        for skill_name in (
            "theme-ebb-strategy",
            "chan-theory-analysis",
            "mainline-and-leaders",
            "market-regime-judge",
        ):
            assert skill_name in sys_txt, f"{key} 缺少 SKILL 目录 {skill_name}"

    # 2) viewer 角色即使在开启 enable_skills 的非 monitor agent 上调用共享写工具，仍受 trader 权限限制
    perm_msg, perm_ok, _ = runner._call_tool(
        AGENTS["fallback"],
        "add_watchlist",
        '{"code":"sz.000001"}',
        "viewer",
        user_id=1,
        enable_skills=True,
    )
    assert perm_ok is False
    assert "交易员权限" in perm_msg

    # 3) 通过大模型工具直接批量绑定 5 只个股
    watch_store.clear_memory_store()
    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "_tables_ensured_key", None)
    stock_map = {
        "浙大网新": {"code": "sh.600797", "name": "浙大网新"},
        "华胜天成": {"code": "sh.600410", "name": "华胜天成"},
        "泰嘉股份": {"code": "sz.002843", "name": "泰嘉股份"},
        "九安医疗": {"code": "sz.002432", "name": "九安医疗"},
        "每日互动": {"code": "sz.300766", "name": "每日互动"},
    }
    monkeypatch.setattr(
        service.stock_store,
        "list_stocks",
        lambda q="", page=1, page_size=10: {
            "items": [stock_map[q]] if q in stock_map else []
        },
    )
    bind_res_str, bind_ok, _ = runner._call_tool(
        AGENTS["fallback"],
        "bind_chan_monitor",
        '{"target":"浙大网新，华胜天成，泰嘉股份，九安医疗， 每日互动"}',
        "viewer",
        user_id=1,
        enable_skills=True,
    )
    assert bind_ok is True
    for code in ("sh.600797", "sh.600410", "sz.002843", "sz.002432", "sz.300766"):
        assert code in bind_res_str

    # 4) 验证 handler._process 对任意文本指令直接走 pipeline.run（不走正则命令拦截）
    pipeline_calls: list[str] = []
    replies: list[str] = []

    async def fake_open_session(uid):
        return {"id": 99, "user_id": uid}

    async def fake_rate_limit(uid, role, is_admin):
        return None

    async def fake_db(fn, *a, **kw):
        if fn is handler.session_store.append_user_message:
            return {"id": 1001}
        return None

    async def fake_pipeline_run(user, session, text, on_delta=None):
        pipeline_calls.append(text)
        if on_delta:
            await on_delta("已由大模型智能体处理")
        return {"message": {"status": "ok", "agent": "monitor", "intent": "ok", "content": "已由大模型智能体处理"}, "route": None}

    async def fake_reply(delta, stream, req_id):
        if delta:
            replies.append(delta)

    monkeypatch.setattr(handler, "_open_session", fake_open_session)
    monkeypatch.setattr(handler, "_rate_limit_hit", fake_rate_limit)
    monkeypatch.setattr(handler, "_db", fake_db)
    monkeypatch.setattr(handler.pipeline, "run", fake_pipeline_run)
    monkeypatch.setattr(handler, "_log_message", lambda *a, **kw: None)

    frame = handler.Frame(
        msg_type="text",
        userid="ChiShengHeng",
        display_name="ChiShengHeng",
        chat_id="ChiShengHeng",
        text="绑定 浙大网新，华胜天成，泰嘉股份，九安医疗， 每日互动 缠论监测",
        msg_id="m_test_1",
        req_id="r_test_1",
    )
    asyncio.run(
        handler._process(frame, fake_reply, {"id": 1, "role": "admin", "is_admin": True}, 0.0)
    )
    assert pipeline_calls == ["绑定 浙大网新，华胜天成，泰嘉股份，九安医疗， 每日互动 缠论监测"]
    assert replies == ["已由大模型智能体处理"]


def test_chan_watch_60m_slots_and_sync():
    from WebAPI.chan_watch import scheduler, syncer, watch_store

    assert "60m" in watch_store.DEFAULT_PERIODS
    scheduler._LAST_EXECUTED_SLOTS.clear()

    # 10:00:45 -> 仅有 5m/15m/30m（A 股上午首根 60m 在 10:30 收盘）
    assert scheduler.due_periods(
        datetime(2026, 12, 17, 10, 0, 45, tzinfo=_BJ), respect_slots=False
    ) == ["5m", "15m", "30m"]

    # 60m 四个精确收盘点：10:30、11:30、14:00、15:00
    for hh, mm in ((10, 30), (11, 30), (14, 0), (15, 0)):
        assert scheduler.due_periods(
            datetime(2026, 12, 17, hh, mm, 45, tzinfo=_BJ), respect_slots=False
        ) == ["5m", "15m", "30m", "60m"]

    # 13:30:45 -> 不在 60m 收盘点（下午 60m 为 14:00 与 15:00）
    assert scheduler.due_periods(
        datetime(2026, 12, 17, 13, 30, 45, tzinfo=_BJ), respect_slots=False
    ) == ["5m", "15m", "30m"]

    # syncer._expected_bar_time("60m") 精确校验
    assert syncer._expected_bar_time("60m", datetime(2026, 12, 17, 10, 0, 0, tzinfo=_BJ)) is None
    assert (
        syncer._expected_bar_time("60m", datetime(2026, 12, 17, 10, 31, 0, tzinfo=_BJ))
        == "2026-12-17 10:30:00"
    )
    assert (
        syncer._expected_bar_time("60m", datetime(2026, 12, 17, 11, 31, 0, tzinfo=_BJ))
        == "2026-12-17 11:30:00"
    )
    assert (
        syncer._expected_bar_time("60m", datetime(2026, 12, 17, 14, 1, 0, tzinfo=_BJ))
        == "2026-12-17 14:00:00"
    )
    assert (
        syncer._expected_bar_time("60m", datetime(2026, 12, 17, 15, 1, 0, tzinfo=_BJ))
        == "2026-12-17 15:00:00"
    )


def test_evaluate_events_pattern_only_on_30m_and_60m(monkeypatch):
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer
    from WebAPI.disclaimer import assert_no_forbidden

    class _T:
        def __init__(self, s: str):
            self._s = s

        def __str__(self) -> str:
            return self._s

    klus = [
        SimpleNamespace(idx=0, close=10.0, low=9.8, high=10.2, time=_T("2026/12/17 11:00")),
        SimpleNamespace(idx=1, close=10.1, low=9.9, high=10.3, time=_T("2026/12/17 13:30")),
    ]

    def _kl_list(kl_type):
        return SimpleNamespace(
            bs_point_lst=None,
            zs_list=[],
            bi_list=[],
            klu_iter=lambda: iter(klus),
        )

    fake_patterns = [
        {
            "type": "double_bottom",
            "name": "W底（双重底）",
            "direction": "buy",
            "confirmed": True,
            "confirm_idx": 1,
            "confirm_time": "2026-12-17",
            "price": 10.1,
            "score": 78,
            "qual": "strong",
            "invalid": False,
            "ref_line_low": 9.8,
            "ref_line_high": 10.1,
            "predict": None,
        },
        {
            "type": "head_shoulders_top",
            "name": "头肩顶",
            "direction": "sell",
            "confirmed": False,
            "confirm_idx": 1,
            "confirm_time": "2026-12-17",
            "price": 10.1,
            "score": 71,
            "qual": "strong",
            "invalid": False,
            "ref_line_low": 9.9,
            "ref_line_high": 10.3,
            "predict": {
                "outcome": "pending",
                "pre_idx": 1,
                "pre_time": "2026-12-17",
                "pre_price": 10.1,
                "pre_ref_price": 10.3,
                "pre_score": 52,
                "tiers": [],
            },
        },
    ]
    monkeypatch.setattr(analyzer, "_serialize_pattern", lambda kl: fake_patterns)

    for p_str, kl_t in (("5m", KL_TYPE.K_5M), ("15m", KL_TYPE.K_15M)):
        chan = SimpleNamespace(kl_datas={kl_t: _kl_list(kl_t)}, conf=None)
        evs = analyzer.evaluate_events("sz.000001", "平安银行", "stock", p_str, klus, chan)
        assert [e for e in evs if e["event_type"] == "pattern_signal"] == []

    for p_str, kl_t in (("30m", KL_TYPE.K_30M), ("60m", KL_TYPE.K_60M)):
        chan = SimpleNamespace(kl_datas={kl_t: _kl_list(kl_t)}, conf=None)
        evs = analyzer.evaluate_events("sz.000001", "平安银行", "stock", p_str, klus, chan)
        pats = [e for e in evs if e["event_type"] == "pattern_signal"]
        assert len(pats) == 2
        assert "买点形态·W底（双重底）(已确认｜78分)" in pats[0]["category_label"]
        assert "卖点形态·头肩顶-预(预测中｜52分)" in pats[1]["category_label"]
        for ev in pats:
            assert_no_forbidden(ev["title"] + "\n" + ev["detail"])


def test_chart_renderer_png_max_100_bars_and_pattern_gating():
    import struct
    from ChanAnalyse.Common.CEnum import DATA_FIELD, KL_TYPE
    from ChanAnalyse.DataAPI.KLineStore import str_to_ctime
    from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit
    from WebAPI.chan_watch import analyzer, chart_renderer

    klus = []
    day_base = datetime(2026, 11, 1, 0, 0, tzinfo=_BJ)
    bar_slots = ((10, 0), (10, 30), (11, 0), (11, 30), (13, 30), (14, 0), (14, 30), (15, 0))
    price = 100.0
    for i in range(150):
        d_off, slot_idx = divmod(i, len(bar_slots))
        bh, bm = bar_slots[slot_idx]
        t = (day_base + timedelta(days=d_off)).replace(hour=bh, minute=bm)
        delta = 1.2 if (i % 14) < 7 else -1.1
        o = price
        c = round(price + delta, 2)
        h = round(max(o, c) + 0.5, 2)
        low = round(min(o, c) - 0.5, 2)
        price = c
        klus.append(
            CKLine_Unit(
                {
                    DATA_FIELD.FIELD_TIME: str_to_ctime(t.strftime("%Y-%m-%d %H:%M:%S")),
                    DATA_FIELD.FIELD_OPEN: o,
                    DATA_FIELD.FIELD_HIGH: h,
                    DATA_FIELD.FIELD_LOW: low,
                    DATA_FIELD.FIELD_CLOSE: c,
                    DATA_FIELD.FIELD_VOLUME: 10000.0 + i * 50.0,
                }
            )
        )

    chan = analyzer.run_chan_in_memory("sh.000688", "30m", klus)
    assert chan is not None

    png_30 = chart_renderer.render_chan_chart_png(
        "sh.000688", "科创50", "30m", chan, KL_TYPE.K_30M, max_bars=100, prev_close=100.0
    )
    assert png_30 is not None
    assert png_30[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png_30) < 2 * 1024 * 1024
    w, h = struct.unpack(">II", png_30[16:24])
    assert w >= 1800 and h >= 1000

    # Verify serialized chart respects max_bars=100 and show_pattern gating
    from WebAPI.serializer import serialize_chan

    ser = serialize_chan(chan, KL_TYPE.K_30M)
    assert len(ser["klines"]) == 150
    png_15 = chart_renderer.render_serialized_chart_png(
        "sh.000688", "科创50", "15m", ser, max_bars=100, show_pattern=False
    )
    assert png_15[:8] == b"\x89PNG\r\n\x1a\n"


def test_wecom_bot_send_image_ws_chunked_upload(monkeypatch):
    import asyncio
    import threading
    from WebAPI.notify.channels import wecom_bot as wecom_bot_ch
    from WebAPI.wecom.bot import WeComBot

    sent_ws_frames = []
    sent_msgs = []

    class _FakeWsMgr:
        async def send_reply(self, req_id, body, cmd):
            sent_ws_frames.append((req_id, cmd, body))
            if cmd == "aibot_upload_media_init":
                return {"errcode": 0, "body": {"upload_id": "up_123"}}
            if cmd == "aibot_upload_media_chunk":
                return {"errcode": 0, "body": {}}
            if cmd == "aibot_upload_media_finish":
                return {"errcode": 0, "body": {"media_id": "media_abc"}}
            return {"errcode": 0, "body": {}}

    class _FakeClient:
        _ws_manager = _FakeWsMgr()

        async def send_message(self, chat_id, body):
            sent_msgs.append((chat_id, body))
            return {"errcode": 0}

    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    try:
        bot = WeComBot(client=_FakeClient())
        bot._loop = loop
        bot._status.state = "online"

        monkeypatch.setattr(wecom_bot_ch, "_get_bot", lambda: bot)
        monkeypatch.setattr(wecom_bot_ch, "_find_chat_id", lambda uid: "user_wx_1")

        ch = wecom_bot_ch.WeComBotChannel()
        res = ch.send(
            "1",
            "标题",
            "正文",
            "markdown",
            images=[{"bytes": b"\x89PNG\r\n\x1a\nfakeimg", "filename": "test.png"}],
        )
        assert res.ok is True
        assert [c[1] for c in sent_ws_frames] == [
            "aibot_upload_media_init",
            "aibot_upload_media_chunk",
            "aibot_upload_media_finish",
        ]
        assert sent_ws_frames[0][2]["type"] == "image"
        assert sent_ws_frames[0][2]["filename"] == "test.png"
        assert len(sent_msgs) == 2
        assert sent_msgs[0][1]["msgtype"] == "markdown"
        assert sent_msgs[1] == ("user_wx_1", {"msgtype": "image", "image": {"media_id": "media_abc"}})
    finally:
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=2)
        loop.close()


def test_scheduler_attaches_charts_per_chunk(monkeypatch):
    from WebAPI.chan_watch import analyzer, chart_renderer, scheduler, watch_store

    watch_store.clear_memory_store()
    scheduler._LAST_EXECUTED_SLOTS.clear()
    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "_tables_ensured_key", None)
    monkeypatch.setattr(watch_store, "list_active_owner_ids", lambda: [1])
    monkeypatch.setattr(
        watch_store,
        "list_subscriptions",
        lambda user_id=None, enabled_only=True: [
            {
                "user_id": 1,
                "code": "sh.000688",
                "name": "科创50",
                "target_type": "index",
                "pct_threshold": 1.0,
                "periods": ["30m"],
            }
        ],
    )
    sent_msgs = []
    monkeypatch.setattr(scheduler.notifier, "notify", lambda msg: sent_msgs.append(msg) or [])
    monkeypatch.setattr(
        analyzer,
        "load_intraday_klus",
        lambda code, period, target_type="stock", history_limit=None, now=None, *, fetch_live=True: (
            [SimpleNamespace(close=1350.0, time="2026-12-17 13:30:00")],
            1330.0,
            "2026-12-17",
        ),
    )
    monkeypatch.setattr(analyzer, "run_chan_in_memory", lambda code, period, klus: SimpleNamespace(kl_datas={}))
    monkeypatch.setattr(
        analyzer,
        "evaluate_events",
        lambda **kw: [
            {
                "event_type": "pattern_signal",
                "event_key": "pat:sh.000688:30m:test",
                "bar_time": "2026/12/17 13:30",
                "period": "30m",
                "direction": "bull",
                "category_label": "买点形态·双底(已确认｜72分)",
                "detail": "触发双底",
                "title": "t",
                "summary": "s",
            }
        ],
    )
    render_calls = []
    monkeypatch.setattr(
        chart_renderer,
        "render_chan_chart_png",
        lambda **kw: render_calls.append(kw) or b"\x89PNG\r\n\x1a\nchart",
    )

    res = scheduler.run_once(
        periods=["30m"],
        sync_kline=False,
        now=datetime(2026, 12, 17, 13, 30, 40, tzinfo=_BJ),
    )
    assert res["messages_sent"] == 1
    assert len(render_calls) == 1
    assert render_calls[0]["max_bars"] == 100
    assert render_calls[0]["show_pattern"] is True
    assert sent_msgs[0].context["images"] == [
        {"bytes": b"\x89PNG\r\n\x1a\nchart", "filename": "sh.000688_30m.png"}
    ]


def test_send_chan_kline_chart_tool(monkeypatch):
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.agents.tools import chan_watch_tools

    monkeypatch.setattr(
        chan_watch_tools.watch_service,
        "resolve_target",
        lambda q: {"code": "sh.000688", "name": "科创50", "target_type": "index"},
    )
    monkeypatch.setattr(
        chan_watch_tools.analyzer,
        "load_intraday_klus",
        lambda *a, **kw: (
            [SimpleNamespace(close=1354.13, time="2026/12/17 13:30")],
            1343.79,
            "2026-12-17",
        ),
    )
    monkeypatch.setattr(
        chan_watch_tools.analyzer,
        "run_chan_in_memory",
        lambda code, period, klus: SimpleNamespace(kl_datas={KL_TYPE.K_30M: object()}),
    )
    captured = {}
    monkeypatch.setattr(
        chan_watch_tools.chart_renderer,
        "render_chan_chart_png",
        lambda **kw: captured.update(kw) or b"\x89PNG\r\n\x1a\nfake",
    )
    sent_imgs = []
    monkeypatch.setattr(
        chan_watch_tools.wecom_bot_channel,
        "_get_bot",
        lambda: SimpleNamespace(send_image=lambda cid, b, filename="": sent_imgs.append((cid, b, filename))),
    )
    monkeypatch.setattr(chan_watch_tools.wecom_bot_channel, "_find_chat_id", lambda uid: "chat_1")

    res = chan_watch_tools.send_chan_kline_chart("科创50", period="30分钟", bars=60, user_id=1)
    assert res["ok"] is True
    assert res["period"] == "30m"
    assert res["bars"] == 60
    assert res["show_pattern"] is True
    assert res["sent_to_wecom"] is True
    assert captured["max_bars"] == 60
    assert sent_imgs[0][0] == "chat_1"


def test_evaluate_events_excludes_single_bar_sharp_move():
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer

    class _MockTime:
        def __init__(self, s: str):
            self._s = s

        def __str__(self) -> str:
            return self._s

    def _mock_chan():
        kl_list = SimpleNamespace(bs_point_lst=None, zs_list=[], bi_list=[])
        return SimpleNamespace(kl_datas={KL_TYPE.K_30M: kl_list})

    # Case 1: 昨收 9.26，前K 8.74 -> 本K 8.35（日跌幅 9.83%，单K急跌 4.46%）
    # 仅保留 跌幅异动(≥3.0%)，不触发 单K急跌
    events_drop = analyzer.evaluate_events(
        code="sh.600797",
        name="浙大网新",
        target_type="stock",
        period="30m",
        klus=[
            SimpleNamespace(idx=0, close=8.74, low=8.70, high=8.80, time=_MockTime("2026/12/17 11:30")),
            SimpleNamespace(idx=1, close=8.35, low=8.30, high=8.75, time=_MockTime("2026/12/17 13:30")),
        ],
        chan=_mock_chan(),
        prev_close=9.26,
        pct_threshold=3.0,
    )
    pct_drop = [ev for ev in events_drop if ev["event_type"] == "pct_move"]
    assert len(pct_drop) == 1
    assert pct_drop[0]["category_label"] == "跌幅异动(≥3.0%)"
    assert ":day:down:" in pct_drop[0]["event_key"]
    assert ":bar" not in pct_drop[0]["event_key"]
    assert "单K急跌" not in f"{pct_drop[0]['title']} {pct_drop[0]['summary']}"

    # Case 2: 昨收 103.5，前K 100.0 -> 本K 104.0（日涨幅 <3%，单K急涨 +4.0%）
    # 不再触发 单K急涨，pct_move 应为空
    events_rise = analyzer.evaluate_events(
        code="sz.000062",
        name="深圳华强",
        target_type="stock",
        period="30m",
        klus=[
            SimpleNamespace(idx=0, close=100.0, low=99.5, high=100.5, time=_MockTime("2026/12/17 11:30")),
            SimpleNamespace(idx=1, close=104.0, low=100.0, high=104.5, time=_MockTime("2026/12/17 13:30")),
        ],
        chan=_mock_chan(),
        prev_close=103.5,
        pct_threshold=3.0,
    )
    assert [ev for ev in events_rise if ev["event_type"] == "pct_move"] == []


def test_scheduler_bear_icon_is_green_down_triangle():
    from WebAPI.chan_watch import scheduler

    dt = datetime(2026, 12, 17, 13, 30, 40, tzinfo=_BJ)
    targets = [
        {
            "code": "sh.600797",
            "name": "浙大网新",
            "target_type": "stock",
            "events": [
                {
                    "event_type": "pct_move",
                    "event_key": "pct:sh.600797:15m:2026/12/17:day:down:3",
                    "bar_time": "2026/12/17 13:30",
                    "period": "15m",
                    "direction": "bear",
                    "category_label": "跌幅异动(≥3.0%)",
                    "detail": "最新价 8.35，较昨收 9.26 下跌 9.83%（2026/12/17 13:30）",
                    "summary": "[15m] 最新价 8.35，较昨收 9.26 下跌 9.83%（2026/12/17 13:30）",
                },
                {
                    "event_type": "pct_move",
                    "event_key": "pct:sh.600797:30m:2026/12/17:day:down:3",
                    "bar_time": "2026/12/17 13:30",
                    "period": "30m",
                    "direction": "bear",
                    "category_label": "跌幅异动(≥3.0%)",
                    "detail": "最新价 8.35，较昨收 9.26 下跌 9.83%（2026/12/17 13:30）",
                    "summary": "[30m] 最新价 8.35，较昨收 9.26 下跌 9.83%（2026/12/17 13:30）",
                },
            ],
        }
    ]
    _, chunks = scheduler._format_consolidated_alerts(dt, ["15m", "30m"], targets)
    assert len(chunks) == 1
    body = chunks[0]["body"]
    assert "🔻" not in body
    assert '<font color="info">▼ 跌幅异动(≥3.0%)</font>' in body
    assert '<font color="info">▼ 15m/30m多周期看空共振' in body
    assert '<font color="info">▼ [30m] 跌幅异动(≥3.0%)</font>' in body


def _make_div_bi(
    is_down: bool,
    begin_val: float,
    end_val: float,
    klu_b,
    klu_e,
    *,
    area: float = 0.0,
    full_area: float = 0.0,
    peak: float = 0.0,
    dif: float = 0.0,
    is_sure: bool = True,
):
    from ChanAnalyse.Common.CEnum import MACD_ALGO

    metrics = {
        MACD_ALGO.AREA: area,
        MACD_ALGO.FULL_AREA: full_area,
        MACD_ALGO.PEAK: peak,
        MACD_ALGO.DIFF_PEAK: dif,
    }
    return SimpleNamespace(
        is_down=lambda: is_down,
        is_sure=is_sure,
        get_begin_klu=lambda: klu_b,
        get_end_klu=lambda: klu_e,
        get_begin_val=lambda: begin_val,
        get_end_val=lambda: end_val,
        cal_macd_metric=lambda algo, is_reverse=False: metrics.get(algo),
    )


def _make_klu(idx: int, close: float, time_str: str, macd_val: float = 0.0):
    class _T:
        def __str__(self) -> str:
            return time_str

    return SimpleNamespace(
        idx=idx,
        close=close,
        low=close - 0.1,
        high=close + 0.1,
        time=_T(),
        macd=SimpleNamespace(macd=macd_val),
    )


def _wrap_chan(kl_type, bi_list, zs_list=None, rate: float = float("inf")):
    bs_lst = SimpleNamespace(last_sure_pos=-1, getSortedBspList=lambda: [])
    kl_list = SimpleNamespace(
        bs_point_lst=bs_lst,
        zs_list=zs_list or [],
        bi_list=bi_list,
    )
    return SimpleNamespace(
        kl_datas={kl_type: kl_list},
        conf=SimpleNamespace(
            bs_point_conf=SimpleNamespace(
                b_conf=SimpleNamespace(divergence_rate=rate, macd_algo="area")
            )
        ),
    )


def test_divergence_rejects_no_new_low_and_half_area_trap():
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer

    # 复现 sh.600410 30m/60m：20.78 远高于 15.59，且 AREA 误算残留红柱(0.003 vs 1.647)
    k0 = _make_klu(0, 15.59, "2026/11/23 10:30", -0.10)
    k1 = _make_klu(1, 30.11, "2026/12/08 14:00", 0.01)
    k2 = _make_klu(2, 20.95, "2026/12/18 15:00", 0.02)
    bi_prev = _make_div_bi(True, 18.40, 15.59, k0, k0, area=1.647, full_area=0.257, peak=0.341, dif=0.803)
    bi_mid = _make_div_bi(False, 15.59, 30.11, k0, k1)
    bi_curr = _make_div_bi(True, 30.11, 20.78, k1, k2, area=0.003, full_area=24.971, peak=1.540, dif=-1.324, is_sure=False)
    chan = _wrap_chan(KL_TYPE.K_60M, [bi_prev, bi_mid, bi_curr])

    events = analyzer.evaluate_events(
        code="sh.600410",
        name="华胜天成",
        target_type="stock",
        period="60m",
        klus=[k0, k1, k2],
        chan=chan,
        prev_close=21.23,
        pct_threshold=10.0,
    )
    assert "bi_divergence" not in {e["event_type"] for e in events}


def test_divergence_rejects_broken_structure_expanding_peak_and_dif_new_low():
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer

    k0 = _make_klu(0, 15.0, "2026/12/10 10:30", -0.20)
    k1 = _make_klu(1, 16.0, "2026/12/17 14:30", -0.08)
    k2 = _make_klu(2, 14.5, "2026/12/18 15:00", -0.03)
    mid = _make_div_bi(False, 15.0, 17.0, k0, k1)

    # 1) 结构破坏（cur_begin >= prev_begin）
    b1_p = _make_div_bi(True, 18.0, 15.0, k0, k0, full_area=5.0, peak=0.5, dif=-0.8)
    b1_c = _make_div_bi(True, 19.0, 14.5, k1, k2, full_area=1.0, peak=0.1, dif=-0.2)
    assert analyzer._analyze_bi_divergence([b1_p, mid, b1_c], _wrap_chan(KL_TYPE.K_30M, [b1_p, mid, b1_c]), klus=[k0, k1, k2])["reason"] == "structure_broken"

    # 2) 峰值未背驰（cur_peak > 0.90 * prev_peak）
    b2_p = _make_div_bi(True, 18.0, 15.0, k0, k0, full_area=5.0, peak=0.5, dif=-0.8)
    b2_c = _make_div_bi(True, 17.0, 14.5, k1, k2, full_area=1.0, peak=0.48, dif=-0.2)
    assert analyzer._analyze_bi_divergence([b2_p, mid, b2_c], _wrap_chan(KL_TYPE.K_30M, [b2_p, mid, b2_c]), klus=[k0, k1, k2])["reason"] == "peak_not_diverged"

    # 3) DIF 创新低
    b3_p = _make_div_bi(True, 18.0, 15.0, k0, k0, full_area=5.0, peak=0.5, dif=-0.4)
    b3_c = _make_div_bi(True, 17.0, 14.5, k1, k2, full_area=1.0, peak=0.1, dif=-0.9)
    assert analyzer._analyze_bi_divergence([b3_p, mid, b3_c], _wrap_chan(KL_TYPE.K_30M, [b3_p, mid, b3_c]), klus=[k0, k1, k2])["reason"] == "dif_not_diverged"

    # 4) DIF 位于零轴错侧（下降笔 prev_dif >= 0）
    b4_p = _make_div_bi(True, 18.0, 15.0, k0, k0, full_area=5.0, peak=0.5, dif=0.3)
    b4_c = _make_div_bi(True, 17.0, 14.5, k1, k2, full_area=1.0, peak=0.1, dif=0.5)
    assert analyzer._analyze_bi_divergence([b4_p, mid, b4_c], _wrap_chan(KL_TYPE.K_30M, [b4_p, mid, b4_c]), klus=[k0, k1, k2])["reason"] == "dif_not_diverged"


def test_divergence_unconfirmed_bi_momentum_turn_guard():
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer

    k0 = _make_klu(0, 21.35, "2026/12/16 09:45", -0.50)
    # 绿柱仍在放大：-0.069 < -0.064 -> 拦截虚笔
    k1_exp = _make_klu(1, 20.94, "2026/12/18 14:30", -0.064)
    k2_exp = _make_klu(2, 20.86, "2026/12/18 15:00", -0.069)
    bi_prev = _make_div_bi(True, 28.84, 21.35, k0, k0, full_area=5.84, peak=0.59, dif=-0.96)
    bi_mid = _make_div_bi(False, 21.35, 22.54, k0, k1_exp)
    bi_curr_exp = _make_div_bi(True, 22.54, 20.71, k1_exp, k2_exp, full_area=0.25, peak=0.07, dif=-0.28, is_sure=False)
    res_exp = analyzer._analyze_bi_divergence(
        [bi_prev, bi_mid, bi_curr_exp],
        _wrap_chan(KL_TYPE.K_30M, [bi_prev, bi_mid, bi_curr_exp]),
        klus=[k0, k1_exp, k2_exp],
    )
    assert res_exp["diverged"] is False
    assert res_exp["reason"] == "momentum_expanding"

    # 绿柱开始收敛/翻红：+0.001 > -0.014 -> 放行虚笔
    k1_turn = _make_klu(1, 17.85, "2026/12/18 14:30", -0.014)
    k2_turn = _make_klu(2, 17.97, "2026/12/18 15:00", 0.001)
    bi_curr_turn = _make_div_bi(True, 22.54, 20.71, k1_turn, k2_turn, full_area=0.25, peak=0.07, dif=-0.28, is_sure=False)
    res_turn = analyzer._analyze_bi_divergence(
        [bi_prev, bi_mid, bi_curr_turn],
        _wrap_chan(KL_TYPE.K_30M, [bi_prev, bi_mid, bi_curr_turn]),
        klus=[k0, k1_turn, k2_turn],
    )
    assert res_turn["diverged"] is True
    assert res_turn["reason"] == "ok"


def test_divergence_zs_mode_uses_bi_in_and_formats_detail():
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from WebAPI.chan_watch import analyzer

    k0 = _make_klu(0, 18.67, "2026/12/10 10:30", -0.60)
    k1 = _make_klu(1, 18.00, "2026/12/18 14:00", -0.14)
    k2 = _make_klu(2, 17.97, "2026/12/18 15:00", -0.11)
    bi_in = _make_div_bi(True, 28.64, 18.67, k0, k0, full_area=20.054, peak=1.438, dif=-0.831)
    bi_mid1 = _make_div_bi(False, 18.67, 20.00, k0, k1)
    bi_small = _make_div_bi(True, 20.00, 18.80, k0, k1, full_area=1.0, peak=0.1, dif=-0.1)
    bi_mid2 = _make_div_bi(False, 18.80, 19.99, k0, k1)
    bi_out = _make_div_bi(True, 19.99, 17.72, k1, k2, full_area=2.120, peak=0.190, dif=-0.134, is_sure=False)
    zs = SimpleNamespace(low=18.67, high=19.99, bi_in=bi_in, bi_out=bi_out)
    chan = _wrap_chan(KL_TYPE.K_60M, [bi_in, bi_mid1, bi_small, bi_mid2, bi_out], zs_list=[zs])

    events = analyzer.evaluate_events(
        code="sh.600418",
        name="江淮汽车",
        target_type="stock",
        period="60m",
        klus=[k0, k1, k2],
        chan=chan,
        prev_close=18.0,
        pct_threshold=10.0,
    )
    div_evs = [e for e in events if e["event_type"] == "bi_divergence"]
    assert len(div_evs) == 1
    detail = div_evs[0]["detail"]
    assert "中枢进入笔" in detail
    assert "中枢背驰" in detail
    assert "绿柱面积" in detail
    assert "峰值" in detail
    assert "DIF" in detail


def test_divergence_real_sh600410_duckdb_regression():
    import os
    from ChanAnalyse.DataAPI.KLineStore import KLineStore
    from WebAPI.chan_service import _duckdb_path
    from WebAPI.chan_watch import analyzer

    db_path = _duckdb_path()
    if not os.path.exists(db_path):
        pytest.skip("local DuckDB not present")
    with KLineStore(db_path, read_only=True) as store:
        df30 = store.query("sh.600410", "K_30M", "NONE")
        if df30.empty or len(df30) < 100:
            pytest.skip("sh.600410 30m data missing in DuckDB")

    # 仅在本地快照仍停在 2026-12-18 收盘时做确定性回归
    klus_30, pc_30, td_30 = analyzer.load_intraday_klus("sh.600410", "30m", fetch_live=False)
    if td_30 != "2026-12-18":
        pytest.skip(f"sh.600410 snapshot moved to {td_30}")

    chan_30 = analyzer.run_chan_in_memory("sh.600410", "30m", klus_30)
    evs_30 = analyzer.evaluate_events("sh.600410", "华胜天成", "stock", "30m", klus_30, chan_30, pc_30, 10.0)
    assert "bi_divergence" not in {e["event_type"] for e in evs_30}

    klus_60, pc_60, _ = analyzer.load_intraday_klus("sh.600410", "60m", fetch_live=False)
    chan_60 = analyzer.run_chan_in_memory("sh.600410", "60m", klus_60)
    evs_60 = analyzer.evaluate_events("sh.600410", "华胜天成", "stock", "60m", klus_60, chan_60, pc_60, 10.0)
    assert "bi_divergence" not in {e["event_type"] for e in evs_60}

    klus_15, pc_15, _ = analyzer.load_intraday_klus("sh.600410", "15m", fetch_live=False)
    chan_15 = analyzer.run_chan_in_memory("sh.600410", "15m", klus_15)
    evs_15 = analyzer.evaluate_events("sh.600410", "华胜天成", "stock", "15m", klus_15, chan_15, pc_15, 10.0)
    div_15 = [e for e in evs_15 if e["event_type"] == "bi_divergence"]
    assert len(div_15) == 1
    assert div_15[0]["category_label"] == "底背驰"


def test_screener_loads_skill_and_filters_targets(monkeypatch):
    import json
    from WebAPI.chan_watch import screener
    from WebAPI.disclaimer import assert_no_forbidden

    captured: dict = {}

    class _FakeMgr:
        def get_index_quotes(self):
            return [
                {"code": "sh.000001", "name": "上证指数", "price": 3350.0, "pct_chg": -0.85, "prev_close": 3378.7},
                {"code": "sz.399006", "name": "创业板指", "price": 2180.0, "pct_chg": -1.42, "prev_close": 2211.4},
                {"code": "sh.000688", "name": "科创50", "price": 980.0, "pct_chg": -1.10, "prev_close": 990.9},
            ]

        def get_breadth(self):
            return {"up_count": 1200, "down_count": 3800, "zt_count": 28, "dt_count": 19}

        def get_sector_ranking(self, limit=5):
            return [{"name": "算力", "pct_chg": 2.1}, {"name": "银行", "pct_chg": 0.6}]

    monkeypatch.setattr(screener, "_is_llm_configured", lambda: True)
    monkeypatch.setattr(screener, "_get_or_load_level_summary", lambda *a, **kw: {"last_close": 20.95, "position_vs_zs": "中枢上方"})
    import WebAPI.data as data_mod

    monkeypatch.setattr(data_mod, "get_manager", lambda: _FakeMgr())

    def fake_complete(system, prompt, timeout, config=None, scene=None):
        captured["system"] = system
        captured["prompt"] = prompt
        captured["scene"] = scene
        return json.dumps(
            {
                "market_regime": "弱势退潮",
                "market_strength": "弱",
                "market_summary": "三大指数同步承压，下跌家数占优，仅保留高确定性风控与强结构观察。",
                "decisions": [
                    {
                        "code": "sh.600410",
                        "send": True,
                        "action": "buy_watch",
                        "confidence": 72,
                        "reason": "推荐买入：弱势中仍守住日线支撑且15m底背驰，留意21.62突破确认。",
                    },
                    {
                        "code": "sz.002843",
                        "send": False,
                        "action": "ignore",
                        "confidence": 30,
                        "reason": "弱势退潮期孤立3%涨幅异动，缺少缠论买卖点共振。",
                    },
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(screener.llm_client, "complete", fake_complete)

    candidates = [
        {
            "code": "sh.600410",
            "name": "华胜天成",
            "target_type": "stock",
            "events": [
                {
                    "period": "15m",
                    "event_type": "bi_divergence",
                    "direction": "bull",
                    "category_label": "底背驰",
                    "bar_time": "2026/12/18 15:00",
                    "detail": "15m 盘整底背驰",
                }
            ],
        },
        {
            "code": "sz.002843",
            "name": "泰嘉股份",
            "target_type": "stock",
            "events": [
                {
                    "period": "5m",
                    "event_type": "pct_move",
                    "direction": "bull",
                    "category_label": "涨幅异动(≥3.0%)",
                    "bar_time": "2026/12/18 15:00",
                    "detail": "较昨收上涨 3.2%",
                }
            ],
        },
    ]

    res = screener.screen_alert_targets(
        candidates,
        now=datetime(2026, 12, 18, 15, 0, tzinfo=_BJ),
        active_periods=["15m", "30m"],
        chan_cache={},
    )
    assert res["status"] == "ok"
    assert res["skill_name"] == "intraday-trade-screener"
    assert captured["scene"] == "chan_watch_screen"
    assert "资深缠论分析师" in captured["system"]
    assert "sh.000001" in captured["prompt"]
    assert "market_breadth" in captured["prompt"]
    assert res["approved_codes"] == {"sh.600410"}
    assert res["passed_count"] == 1
    assert res["filtered_count"] == 1
    # 禁词自动脱敏
    assert_no_forbidden(res["decisions_by_code"]["sh.600410"]["reason"])
    assert "推荐买入" not in res["decisions_by_code"]["sh.600410"]["reason"]


def test_screener_fallback_on_llm_error_and_bad_json(monkeypatch):
    from WebAPI.chan_watch import screener
    from WebAPI.llm_client import LLMError

    monkeypatch.setattr(screener, "_is_llm_configured", lambda: True)
    monkeypatch.setattr(screener, "collect_market_context", lambda *a, **kw: {})
    monkeypatch.setattr(screener, "build_candidate_payload", lambda *a, **kw: [])

    candidates = [{"code": "sh.600410", "name": "华胜天成", "target_type": "stock", "events": []}]

    def raise_err(*a, **kw):
        raise LLMError("timeout")

    monkeypatch.setattr(screener.llm_client, "complete", raise_err)
    res_err = screener.screen_alert_targets(
        candidates,
        now=datetime(2026, 12, 18, 15, 0, tzinfo=_BJ),
        active_periods=["30m"],
    )
    assert res_err["status"] == "fallback"
    assert res_err["approved_codes"] == {"sh.600410"}

    monkeypatch.setattr(screener.llm_client, "complete", lambda *a, **kw: "not json at all")
    res_bad = screener.screen_alert_targets(
        candidates,
        now=datetime(2026, 12, 18, 15, 0, tzinfo=_BJ),
        active_periods=["30m"],
    )
    assert res_bad["status"] == "fallback"
    assert res_bad["approved_codes"] == {"sh.600410"}


def test_scheduler_run_once_applies_llm_screener_and_skips_filtered_charts(monkeypatch):
    from WebAPI.chan_watch import analyzer, chart_renderer, scheduler, screener, watch_store
    from WebAPI.disclaimer import assert_no_forbidden

    watch_store.clear_memory_store()
    scheduler._LAST_EXECUTED_SLOTS.clear()
    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "_tables_ensured_key", None)
    monkeypatch.setattr(watch_store, "list_active_owner_ids", lambda: [1])

    watch_store.upsert_subscription(1, "sh.600410", name="华胜天成", target_type="stock", periods=["30m"])
    watch_store.upsert_subscription(1, "sz.002843", name="泰嘉股份", target_type="stock", periods=["30m"])

    sent_msgs: list = []
    rendered_codes: list[str] = []
    monkeypatch.setattr(scheduler.notifier, "notify", lambda msg: sent_msgs.append(msg) or [])
    monkeypatch.setattr(
        analyzer,
        "load_intraday_klus",
        lambda code, period, target_type="stock", history_limit=240, now=None, *, fetch_live=True: (
            [SimpleNamespace(close=20.0, time="2026-12-18 14:30:00")],
            20.0,
            "2026-12-18",
        ),
    )
    monkeypatch.setattr(analyzer, "run_chan_in_memory", lambda code, period, klus: object())

    def fake_eval(code, name, target_type, period, klus, chan, prev_close=None, pct_threshold=None, **kw):
        if code in ("sh.600410", "sz.002843"):
            return [
                {
                    "event_type": "bi_divergence",
                    "event_key": f"div:{code}:{period}",
                    "bar_time": "2026/12/18 14:30",
                    "period": period,
                    "direction": "bull",
                    "category_label": "底背驰",
                    "detail": f"{name} 触发测试底背驰",
                    "title": "t",
                    "summary": "s",
                }
            ]
        return []

    monkeypatch.setattr(analyzer, "evaluate_events", fake_eval)
    monkeypatch.setattr(
        chart_renderer,
        "render_chan_chart_png",
        lambda **kw: rendered_codes.append(kw["code"]) or b"\x89PNG\r\n\x1a\nchart",
    )
    monkeypatch.setattr(
        screener,
        "screen_alert_targets",
        lambda candidates, **kw: {
            "status": "ok",
            "skill_name": "intraday-trade-screener",
            "market_assessment": {
                "market_regime": "震荡轮动",
                "market_strength": "中性偏弱",
                "market_summary": "指数中枢内震荡，只保留结构清晰标的。",
            },
            "approved_codes": {"sh.600410"},
            "decisions_by_code": {
                "sh.600410": {
                    "code": "sh.600410",
                    "send": True,
                    "action": "buy_watch",
                    "confidence": 78,
                    "reason": "大盘震荡背景下该股结构清晰，关注前高突破。",
                },
                "sz.002843": {
                    "code": "sz.002843",
                    "send": False,
                    "action": "ignore",
                    "confidence": 35,
                    "reason": "中枢内无明显盈亏比。",
                },
            },
            "passed_count": 1,
            "filtered_count": 1,
        },
    )

    res = scheduler.run_once(
        periods=["30m"],
        sync_kline=False,
        now=datetime(2026, 12, 18, 14, 30, 40, tzinfo=_BJ),
    )
    assert res["messages_sent"] == 1
    assert res["screened_targets"] == 2
    assert res["passed_targets"] == 1
    assert res["filtered_targets"] == 1
    assert rendered_codes == ["sh.600410"]
    assert len(sent_msgs) == 1
    body = sent_msgs[0].body
    assert "🌐 **大盘强弱研判**" in body
    assert "🧠 **交易初筛**" in body
    assert "sh.600410" in body
    assert "sz.002843" not in body
    assert_no_forbidden(body)


def test_scheduler_run_once_sends_nothing_when_all_filtered(monkeypatch):
    from WebAPI.chan_watch import analyzer, scheduler, screener, watch_store

    watch_store.clear_memory_store()
    scheduler._LAST_EXECUTED_SLOTS.clear()
    monkeypatch.setattr(watch_store, "PG_DSN", "")
    monkeypatch.setattr(watch_store, "_tables_ensured_key", None)
    monkeypatch.setattr(watch_store, "list_active_owner_ids", lambda: [1])

    watch_store.upsert_subscription(1, "sz.002843", name="泰嘉股份", target_type="stock", periods=["30m"])

    sent_msgs: list = []
    monkeypatch.setattr(scheduler.notifier, "notify", lambda msg: sent_msgs.append(msg) or [])
    monkeypatch.setattr(
        analyzer,
        "load_intraday_klus",
        lambda code, period, target_type="stock", history_limit=240, now=None, *, fetch_live=True: (
            [SimpleNamespace(close=10.0, time="2026-12-18 14:30:00")],
            10.0,
            "2026-12-18",
        ),
    )
    monkeypatch.setattr(analyzer, "run_chan_in_memory", lambda code, period, klus: object())
    monkeypatch.setattr(
        analyzer,
        "evaluate_events",
        lambda code, name, target_type, period, klus, chan, prev_close=None, pct_threshold=None, **kw: (
            [
                {
                    "event_type": "pct_move",
                    "event_key": f"pct:{code}:{period}",
                    "bar_time": "2026/12/18 14:30",
                    "period": period,
                    "direction": "bull",
                    "category_label": "涨幅异动(≥3.0%)",
                    "detail": "孤立异动",
                    "title": "t",
                    "summary": "s",
                }
            ]
            if code == "sz.002843"
            else []
        ),
    )
    monkeypatch.setattr(
        screener,
        "screen_alert_targets",
        lambda candidates, **kw: {
            "status": "ok",
            "skill_name": "intraday-trade-screener",
            "market_assessment": {
                "market_regime": "单边下跌",
                "market_strength": "弱",
                "market_summary": "普跌风险释放期，拦截个股买点噪声。",
            },
            "approved_codes": set(),
            "decisions_by_code": {
                "sz.002843": {
                    "code": "sz.002843",
                    "send": False,
                    "action": "ignore",
                    "confidence": 20,
                    "reason": "单边下跌环境拦截孤立脉冲。",
                }
            },
            "passed_count": 0,
            "filtered_count": 1,
        },
    )

    res = scheduler.run_once(
        periods=["30m"],
        sync_kline=False,
        now=datetime(2026, 12, 18, 14, 30, 40, tzinfo=_BJ),
    )
    assert res["messages_sent"] == 0
    assert res["passed_targets"] == 0
    assert res["filtered_targets"] == 1
    assert sent_msgs == []
