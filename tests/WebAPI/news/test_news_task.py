"""新闻采集任务契约：代码集合、刷新调用、每日循环门控与 lifespan 接入。"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest

from WebAPI import app as app_module
from WebAPI.tasks import news


def test_collect_codes_unions_watchlist_monitor_and_signals(monkeypatch):
    observed: dict = {}

    monkeypatch.setattr(
        news.watchlist_store,
        "list_folders",
        lambda: [{"id": 1, "codes": ["sz.000001", "600000"]}],
    )
    monkeypatch.setattr(
        news.monitor_store,
        "list_monitoring",
        lambda: [{"code": "000002"}],
    )

    def fake_list_events(**kwargs):
        observed.update(kwargs)
        return {"items": [{"code": "300001"}, {"code": ""}], "total": 2}

    monkeypatch.setattr(news.signal_store, "list_events", fake_list_events)

    codes = news._collect_codes()

    assert set(codes) == {"sz.000001", "sh.600000", "sz.000002", "sz.300001"}
    assert observed["date_from"] == (date.today() - timedelta(days=7)).isoformat()
    assert observed["kind"] == ""


def test_collect_codes_survives_source_errors(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("pg down")

    monkeypatch.setattr(news.watchlist_store, "list_folders", boom)
    monkeypatch.setattr(news.monitor_store, "list_monitoring", boom)
    monkeypatch.setattr(news.signal_store, "list_events", boom)

    assert news._collect_codes() == []


def test_run_news_fetch_uses_code_set_and_lookback(monkeypatch):
    captured: dict = {}

    monkeypatch.setattr(news, "_collect_codes", lambda: ["sz.000001"])
    monkeypatch.setattr(news, "NEWS_LOOKBACK_DAYS", 3)

    def fake_refresh(codes=None, days=None):
        captured["codes"] = codes
        captured["days"] = days
        return {"fetched": 1, "inserted": 1, "failed_dates": []}

    monkeypatch.setattr(news.news_service, "refresh", fake_refresh)

    assert news.run_news_fetch(7) == {
        "fetched": 1,
        "inserted": 1,
        "failed_dates": [],
    }
    assert captured == {"codes": ["sz.000001"], "days": 3}


def test_news_loop_disabled_returns_without_scheduling(monkeypatch):
    monkeypatch.setattr(news, "NEWS_ENABLED", False)
    called: list = []
    monkeypatch.setattr(
        news.task_manager, "record", lambda *a, **kw: called.append("record")
    )

    asyncio.run(news.news_loop())

    assert called == []


def test_news_loop_waits_then_records_and_continues_on_error(monkeypatch):
    sleeps: list[float] = []
    recorded: list = []

    monkeypatch.setattr(news, "NEWS_ENABLED", True)
    monkeypatch.setattr(news, "NEWS_FETCH_AT", "18:10")
    monkeypatch.setattr(news, "_seconds_until", lambda hhmm: 7.0)

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:  # 第二轮等待时退出循环
            raise asyncio.CancelledError()

    def fake_record(kind, fn, params=None):
        recorded.append(kind)
        raise RuntimeError("single failure")

    monkeypatch.setattr(news.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(news.task_manager, "record", fake_record)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(news.news_loop())

    assert sleeps == [7.0, 7.0]
    assert recorded == ["news_fetch"]


def _run_lifespan_with_news_flag(monkeypatch, enabled: bool) -> list:
    created: list = []

    async def fake_loop():
        created.append("news")

    async def noop_async():
        return None

    monkeypatch.setattr(news, "news_loop", fake_loop)
    monkeypatch.setattr(news, "NEWS_ENABLED", enabled)
    monkeypatch.setattr(app_module, "BSP_CATCHUP_ENABLED", False)
    monkeypatch.setattr(app_module, "STRATEGY_SCAN_ENABLED", False)
    monkeypatch.setattr(app_module, "WECOM_ENABLED", False)
    monkeypatch.setattr(app_module.signal_sync, "SIGNAL_SYNC_ENABLED", False)
    monkeypatch.setattr(app_module.alert_engine, "ALERT_QUOTE_ENABLED", False)
    monkeypatch.setattr(
        app_module.system_store, "ensure_permission_seeds", lambda: None
    )
    monkeypatch.setattr(app_module.task_manager, "start", noop_async)
    monkeypatch.setattr(app_module.task_manager, "stop", noop_async)
    # 日终链路不启动，避免真实定时器与子进程
    from WebAPI.tasks import eod as eod_chain

    monkeypatch.setattr(eod_chain, "EOD_CHAIN_ENABLED", False)

    async def scenario():
        async with app_module._lifespan(app_module.app):
            await asyncio.sleep(0)

    asyncio.run(scenario())
    return created


def test_lifespan_skips_news_loop_when_disabled(monkeypatch):
    assert _run_lifespan_with_news_flag(monkeypatch, False) == []


def test_lifespan_starts_news_loop_when_enabled(monkeypatch):
    assert _run_lifespan_with_news_flag(monkeypatch, True) == ["news"]
