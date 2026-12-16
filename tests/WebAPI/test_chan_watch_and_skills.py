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
    assert listed["count"] >= 4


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

    m1 = handler._match_command("绑定深圳华强的缠论监测")
    assert m1 is not None and m1[0] == "chan_watch_bind" and m1[1].group(1) == "深圳华强"
    m2 = handler._match_command("解绑深圳华强的缠论监测")
    assert m2 is not None and m2[0] == "chan_watch_unbind" and m2[1].group(1) == "深圳华强"
    m3 = handler._match_command("查看缠论监测")
    assert m3 is not None and m3[0] == "chan_watch_list"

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

    bi_prev_same = SimpleNamespace(
        is_down=lambda: False,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_prev,
        get_end_val=lambda: 102.0,
        cal_macd_metric=lambda algo, is_reverse=False: 12.0,
    )
    bi_mid = SimpleNamespace(
        is_down=lambda: True,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_prev,
        get_end_val=lambda: 98.0,
    )
    bi_curr = SimpleNamespace(
        is_down=lambda: False,
        get_begin_klu=lambda: klu_prev,
        get_end_klu=lambda: klu_curr,
        get_end_val=lambda: 103.5,
        cal_macd_metric=lambda algo, is_reverse=False: 6.0,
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
        kl_datas={KL_TYPE.K_5M: kl_list},
        conf=SimpleNamespace(bs_point_conf=SimpleNamespace(b_conf=SimpleNamespace(divergence_rate=0.9, macd_algo="area"))),
    )
    monkeypatch.setattr(analyzer, "cal_last_divergence", lambda lst, conf: True)

    events = analyzer.evaluate_events(
        code="sz.000062",
        name="深圳华强",
        target_type="stock",
        period="5m",
        klus=[klu_prev, klu_curr],
        chan=chan,
        prev_close=100.0,
        pct_threshold=3.0,
    )
    types = {ev["event_type"] for ev in events}
    assert types == {"pct_move", "bsp_signal", "zs_transition", "bi_divergence"}
    bsp_ev = next(ev for ev in events if ev["event_type"] == "bsp_signal")
    assert "预测/未确认" in bsp_ev["title"]
    zs_ev = next(ev for ev in events if ev["event_type"] == "zs_transition")
    assert "向上突破离开" in zs_ev["title"]


def test_chan_watch_scheduler_windows():
    from WebAPI.chan_watch import scheduler

    scheduler._LAST_EXECUTED_SLOTS.clear()
    # 09:30 开盘未收盘，不触发
    assert scheduler.due_periods(datetime(2026, 12, 16, 9, 30, 10, tzinfo=_BJ), respect_slots=False) == []
    # 09:35 首个 5m 收盘，仅触发 5m
    assert scheduler.due_periods(datetime(2026, 12, 16, 9, 35, 10, tzinfo=_BJ), respect_slots=False) == ["5m"]
    # 10:30 整点，5m/15m/30m 均触发
    assert scheduler.due_periods(datetime(2026, 12, 16, 10, 30, 15, tzinfo=_BJ), respect_slots=False) == [
        "5m",
        "15m",
        "30m",
    ]
    # 13:00 下午开盘未收盘，不触发
    assert scheduler.due_periods(datetime(2026, 12, 16, 13, 0, 10, tzinfo=_BJ), respect_slots=False) == []
    # 周末不触发
    assert scheduler.due_periods(datetime(2026, 12, 19, 10, 30, 10, tzinfo=_BJ), respect_slots=False) == []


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
    # 盘中已同步 5m/15m/30m 的标的不重复刷 5/15/30，仅补日周月和 60m
    assert ["K_DAY", "K_WEEK", "K_MON"] in by_code["sh.000001"]
    assert ["K_60M"] in by_code["sh.000001"]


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

    # 快捷绑定命令应直达 chan_watch_bind
    for txt in (
        "监控 泰嘉股份",
        "监测 泰嘉股份",
        "把泰嘉股份加入监控",
        "泰嘉股份加入监测",
        "绑定泰嘉股份的缠论监测",
    ):
        matched = handler._match_command(txt)
        assert matched is not None and matched[0] == "chan_watch_bind"
        assert matched[1].group(1) == "泰嘉股份"

    for txt in ("取消监控 泰嘉股份", "移出监测 泰嘉股份", "把泰嘉股份取消监控"):
        matched = handler._match_command(txt)
        assert matched is not None and matched[0] == "chan_watch_unbind"
        assert matched[1].group(1) == "泰嘉股份"

    for txt in ("查看监测", "查看监控", "监测列表", "查看缠论监测"):
        matched = handler._match_command(txt)
        assert matched is not None and matched[0] == "chan_watch_list"

    # 自然语言问句不能被命令正则误截胡
    assert handler._match_command("监测 泰嘉股份 判断其是否存在背离情况") is None
    assert handler._match_command("现在监控哪些票") is None

    # 大模型未激活/未配置时给出明确操作提示
    def boom_stream(*args, **kwargs):
        raise llm_client.LLMError("LLM 未配置")

    monkeypatch.setattr(runner.llm_client, "chat_stream", boom_stream)
    res = runner.run_agent(AGENTS["fallback"], [{"role": "user", "content": "hi"}], "viewer", lambda d: None, timeout=5)
    assert res.status == "error"
    assert res.content == runner.LLM_UNCONFIGURED_TEXT
    assert "LLM" in res.content and "监控" in res.content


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
