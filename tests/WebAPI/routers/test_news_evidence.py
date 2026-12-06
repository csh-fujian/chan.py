"""新闻证据注入：QA prompt 位置、归因 prompt 追加、信号详情附新闻。"""

from __future__ import annotations

from datetime import datetime

import pytest

from WebAPI import llm_prompts
from WebAPI.routers import monitor as monitor_router
from WebAPI.routers import qa as qa_router
from WebAPI.routers import signals as signals_router
from WebAPI.signals import signal_store

pytestmark = pytest.mark.anyio


def _ms(day: int = 5) -> int:
    return int(datetime(2026, 12, day, 12).timestamp() * 1000)


# ---- QA prompt ----


def test_qa_prompt_places_news_between_context_and_question():
    news = "【近期公告与新闻】\n- 2026-12-05 2026年年度报告（eastmoney）"

    prompt = qa_router._compose_prompt("结构上下文", news, "分析平安银行")

    assert prompt == (
        "结构上下文\n\n"
        "【近期公告与新闻】\n- 2026-12-05 2026年年度报告（eastmoney）\n\n"
        "【用户问题】\n分析平安银行"
    )
    assert prompt.index("结构上下文") < prompt.index("近期公告与新闻")
    assert prompt.index("近期公告与新闻") < prompt.index("【用户问题】")


def test_qa_prompt_without_news_keeps_legacy_format():
    assert qa_router._compose_prompt("结构上下文", "", "问题") == (
        "结构上下文\n\n【用户问题】\n问题"
    )
    assert qa_router._compose_prompt("", "", "问题") == "问题"


async def test_qa_ask_composes_news_between_context_and_question(
    client, user_header, monkeypatch
):
    prompts: list[str] = []

    monkeypatch.setattr(qa_router.qa_store, "get_setting", lambda *a, **k: None)
    monkeypatch.setattr(
        qa_router,
        "resolve_llm_config",
        lambda: {"model": "m", "base_url": "http://x", "api_key": "k", "timeout": 1.0},
    )

    scenes: list[str | None] = []

    def fake_stream(system, prompt, timeout, config=None, scene=None):
        scenes.append(scene)
        prompts.append(prompt)
        yield "回答"

    monkeypatch.setattr(qa_router, "complete_stream", fake_stream)
    monkeypatch.setattr(
        qa_router,
        "build_structure_context",
        lambda code, period: "结构上下文",
    )
    monkeypatch.setattr(
        qa_router,
        "build_news_context",
        lambda code: "【近期公告与新闻】\n- 2026-12-05 年报（eastmoney）",
    )
    monkeypatch.setattr(
        qa_router.qa_store,
        "create_record",
        lambda user_id, question, answer: {
            "id": 1,
            "question": question,
            "answer": answer,
        },
    )

    resp = await client.post(
        "/api/qa",
        json={"question": "分析平安银行", "code": "000001", "period": "K_DAY"},
        headers=user_header,
    )

    assert resp.status_code == 200
    assert prompts == [
        "结构上下文\n\n"
        "【近期公告与新闻】\n- 2026-12-05 年报（eastmoney）\n\n"
        "【用户问题】\n分析平安银行"
    ]
    assert "回答" in resp.text
    assert scenes == ["qa"]


# ---- 归因 prompt ----


def _monitor() -> dict:
    return {
        "code": "sh.600000",
        "name": "浦发银行",
        "kl_type": "K_DAY",
        "entry_price": 10.0,
        "sold_price": 9.5,
        "pnl_pct": -5.0,
        "monitor_start_time": "2026-11-01",
        "sold_at": "2026-12-01",
    }


def test_attribution_prompt_appends_news_as_evidence_only():
    prompt = llm_prompts.build_attribution_prompt(
        _monitor(),
        news=[
            {"title": "2026年年度报告", "source": "eastmoney", "published_at": _ms(5)}
        ],
    )

    assert "近期公告与新闻（仅作解释证据，不改变结构判断）" in prompt
    assert "- 2026-12-05 2026年年度报告（eastmoney）" in prompt
    # 新闻段在交易数据之后、不替换原有归因要求
    assert prompt.index("最终盈利") < prompt.index("近期公告与新闻")


def test_attribution_prompt_backward_compatible_without_news():
    without = llm_prompts.build_attribution_prompt(_monitor())
    with_none = llm_prompts.build_attribution_prompt(_monitor(), news=None)
    with_empty = llm_prompts.build_attribution_prompt(_monitor(), news=[])

    assert without == with_none == with_empty
    assert "近期公告与新闻" not in without


async def test_monitor_analyze_passes_news_into_attribution_prompt(client, monkeypatch):
    prompts: list[str] = []

    monkeypatch.setattr(monitor_router, "get_monitor", lambda monitor_id: _monitor())
    monkeypatch.setattr(
        monitor_router,
        "resolve_llm_config",
        lambda: {"model": "m", "base_url": "http://x", "api_key": "k", "timeout": 1.0},
    )

    scenes: list[str | None] = []

    def fake_complete(system, prompt, timeout, config=None, scene=None):
        scenes.append(scene)
        prompts.append(prompt)
        return "【归因类别】缠论失效"

    monkeypatch.setattr(monitor_router, "complete", fake_complete)
    monkeypatch.setattr(monitor_router, "save_attribution", lambda *a, **k: None)
    monkeypatch.setattr(monitor_router, "get_attribution", lambda monitor_id: [])
    monkeypatch.setattr(
        monitor_router.news_store,
        "latest_for_codes",
        lambda codes, limit=5: {
            "sh.600000": [
                {
                    "title": "2026年年度报告",
                    "source": "eastmoney",
                    "published_at": _ms(5),
                }
            ]
        },
    )

    resp = await client.post("/api/monitor/7/analyze")

    assert resp.status_code == 200
    assert prompts
    assert "近期公告与新闻（仅作解释证据，不改变结构判断）" in prompts[0]
    assert "- 2026-12-05 2026年年度报告（eastmoney）" in prompts[0]
    assert scenes == ["attribution"]


# ---- 信号详情 ----


def _event(**overrides) -> dict:
    event = {
        "id": 7,
        "kind": "bsp",
        "market": "cn",
        "code": "sh.600000",
        "kl_type": "K_DAY",
        "type": "1buy",
        "direction": "buy",
        "time_key": "2026-12-05",
        "dedup_key": "bsp:sh.600000:1buy:2026-12-05",
        "grade_score": 60.0,
        "payload": {},
        "source_ref": "bsp",
        "status": "active",
        "backfilled": False,
        "first_seen_at": 1700000000000,
        "last_seen_at": 1700000000000,
        "closed_at": None,
    }
    event.update(overrides)
    return event


async def test_signal_detail_attaches_top_five_news(client, user_header, monkeypatch):
    monkeypatch.setattr(signal_store, "get_event", lambda event_id: _event())
    monkeypatch.setattr(signal_store, "list_outcomes", lambda event_id: [])
    seen: dict = {}

    def fake_latest(codes, limit=5):
        seen.update({"codes": codes, "limit": limit})
        return {"sh.600000": [{"title": "公告", "source": "eastmoney"}]}

    monkeypatch.setattr(signals_router.news_store, "latest_for_codes", fake_latest)

    resp = await client.get("/api/signals/7", headers=user_header)

    assert resp.status_code == 200
    assert resp.json()["news"] == [{"title": "公告", "source": "eastmoney"}]
    assert seen == {"codes": ["sh.600000"], "limit": 5}


async def test_signal_detail_news_failure_returns_empty(client, user_header, monkeypatch):
    monkeypatch.setattr(signal_store, "get_event", lambda event_id: _event())
    monkeypatch.setattr(signal_store, "list_outcomes", lambda event_id: [])

    def boom(*args, **kwargs):
        raise RuntimeError("pg down")

    monkeypatch.setattr(signals_router.news_store, "latest_for_codes", boom)

    resp = await client.get("/api/signals/7", headers=user_header)

    assert resp.status_code == 200
    assert resp.json()["news"] == []
