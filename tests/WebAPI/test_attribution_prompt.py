# -*- coding: utf-8 -*-
"""交易归因升级（Phase 6 Task 6.5）：「建仓时点」证据与 prompt 护栏。

覆盖：
1. 证据按 ``monitor_start_time`` 对应的交易日读取（不是今天）；
2. 当时无数据 → ``None``，prompt 写「当时无该数据」；
3. 🔴 建仓日无资金数据、今日有 → 不得用今日数值冒充；
4. ``evidence=None`` 时 8 字段 prompt 逐字不变；
5. 输出协议三段不变；
6. 入口守卫（pnl>=5 / LLM 未配置 → 400）与既有语义一致；
7. prompt 含历史胜率证据与免责；
8. prompt / system prompt 不含禁用词。
"""

from __future__ import annotations

from datetime import date

import httpx
import pytest

from WebAPI import attribution_evidence, llm_prompts
from WebAPI.app import app
from WebAPI.disclaimer import DISCLAIMER, assert_no_forbidden
from WebAPI.routers import monitor as monitor_router

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _monitor(**overrides) -> dict:
    monitor = {
        "code": "sh.600000",
        "name": "浦发银行",
        "kl_type": "K_DAY",
        "entry_price": 10.0,
        "sold_price": 9.5,
        "pnl_pct": -5.0,
        "monitor_start_time": "2026-11-03 09:31:00",
        "sold_at": "2026-12-01",
    }
    monitor.update(overrides)
    return monitor


def _empty_events(**kwargs) -> dict:
    return {"items": [], "total": 0, "page": 1, "page_size": 1}


def _patch_empty(monkeypatch) -> None:
    """把所有证据源换成「无数据」，保证测试不触网、不连 PG、不碰真实库。"""
    monkeypatch.setattr(
        attribution_evidence.kl_reader,
        "money_flow_snapshot",
        lambda codes, trade_date: {},
    )
    monkeypatch.setattr(
        attribution_evidence.kl_reader, "sector_daily", lambda *a, **k: []
    )
    monkeypatch.setattr(
        attribution_evidence.bsp_store, "get_bsp_by_code", lambda *a, **k: []
    )
    monkeypatch.setattr(
        attribution_evidence.stock_store,
        "list_sector_memberships",
        lambda *a, **k: {},
    )
    monkeypatch.setattr(
        attribution_evidence.bsp_store, "get_industries_for_codes", lambda *a, **k: {}
    )
    monkeypatch.setattr(
        attribution_evidence.prediction_store, "list_events", _empty_events
    )
    monkeypatch.setattr(
        attribution_evidence.signal_store,
        "outcome_summary",
        lambda *a, **k: None,
    )


def _client() -> httpx.AsyncClient:
    """独立 ASGI 客户端（analyze 端点无鉴权，直接打即可）。"""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


# ---- 1. 证据按建仓时点读取 ----


def test_evidence_uses_monitor_start_time_not_today(monkeypatch):
    seen: dict = {}
    _patch_empty(monkeypatch)

    def fake_snapshot(codes, trade_date):
        seen["money"] = (list(codes), trade_date)
        return {}

    def fake_sector(trade_date, sector_type=None):
        seen["sector"] = trade_date
        return []

    def fake_events(**kwargs):
        seen["sentiment_date_to"] = kwargs.get("date_to")
        return _empty_events()

    monkeypatch.setattr(
        attribution_evidence.kl_reader, "money_flow_snapshot", fake_snapshot
    )
    monkeypatch.setattr(
        attribution_evidence.kl_reader, "sector_daily", fake_sector
    )
    monkeypatch.setattr(
        attribution_evidence.prediction_store, "list_events", fake_events
    )

    evidence = attribution_evidence.collect_entry_evidence(_monitor())

    assert evidence["trade_date"] == "2026-11-03"
    # 资金/板块按建仓日取；情绪只取「不晚于建仓日」的最近判定。
    assert seen["money"] == (["sh.600000"], "2026-11-03")
    assert seen["sector"] == "2026-11-03"
    assert seen["sentiment_date_to"] == "2026-11-03"
    assert seen["money"][1] != date.today().isoformat()


# ---- 2. 当时无数据 → None + 显式文案 ----


def test_missing_historical_data_yields_none_and_text(monkeypatch):
    _patch_empty(monkeypatch)

    evidence = attribution_evidence.collect_entry_evidence(_monitor())

    assert evidence["structure"] is None
    assert evidence["money_flow"] is None
    assert evidence["sector"] is None
    assert evidence["sentiment"] is None
    assert evidence["history"] is None

    prompt = llm_prompts.build_attribution_prompt(_monitor(), evidence=evidence)
    for label in ("结构", "资金流", "情绪", "历史胜率"):
        assert f"- {label}：当时无该数据" in prompt
    # 板块段显式标注「按当前板块归属匹配」，避免被当成建仓时点分类。
    assert "- 板块（按当前板块归属匹配，非建仓时点分类）：当时无该数据" in prompt
    assert DISCLAIMER in prompt


# ---- 3. 🔴 绝不用当前值冒充当时值 ----


def test_never_substitutes_current_values(monkeypatch):
    today = date.today().isoformat()
    calls: list[str] = []
    _patch_empty(monkeypatch)

    def fake_snapshot(codes, trade_date):
        calls.append(trade_date)
        if trade_date == today:
            # 「今日」有一条极具辨识度的资金数据；若被误用会出现在 prompt 里。
            return {
                "sh.600000": {
                    "trade_date": today,
                    "main_net_inflow": 987654321.0,
                    "main_net_inflow_rate": 0.42,
                    "retail_net_inflow": -123456789.0,
                    "main_streak_days": 9,
                }
            }
        return {}

    monkeypatch.setattr(
        attribution_evidence.kl_reader, "money_flow_snapshot", fake_snapshot
    )

    evidence = attribution_evidence.collect_entry_evidence(_monitor())
    prompt = llm_prompts.build_attribution_prompt(_monitor(), evidence=evidence)

    assert evidence["money_flow"] is None
    assert "- 资金流：当时无该数据" in prompt
    assert "987654321" not in prompt
    assert "98,765.43" not in prompt
    assert "42.00%" not in prompt
    # 只按建仓日读取，从未向「今日」要数据。
    assert calls and all(day == "2026-11-03" for day in calls)


# ---- 4. evidence=None 时 8 字段逐字不变 ----


def test_prompt_unchanged_when_evidence_is_none():
    monitor = _monitor()
    expected = "\n".join(
        [
            "请对以下监控完成的交易标的做归因分析：",
            "- 标的代码：sh.600000",
            "- 标的名称：浦发银行",
            "- K线级别：K_DAY",
            "- 建仓价格：10.0",
            "- 平仓价格：9.5",
            "- 最终盈利（%）：-5.0",
            "- 监控开始时间：2026-11-03 09:31:00",
            "- 平仓时间：2026-12-01",
            "",
            "注意：最终盈利低于 5%，请按输出协议给出归因结论。",
        ]
    )

    assert llm_prompts.build_attribution_prompt(monitor) == expected
    assert llm_prompts.build_attribution_prompt(monitor, evidence=None) == expected
    assert llm_prompts.build_attribution_prompt(monitor, news=[]) == expected
    assert llm_prompts.build_attribution_prompt(
        monitor, news=None, evidence=None
    ) == expected


# ---- 5. 输出协议三段不变 ----


def test_output_protocol_three_sections_unchanged():
    system = llm_prompts.ATTRIBUTION_SYSTEM_PROMPT

    assert (
        system.index("【归因类别】")
        < system.index("【失败原因总结】")
        < system.index("【依据】")
    )
    assert "【归因类别】计算逻辑错误 或 缠论失效" in system
    assert "2-4 句话给出失败原因总结" in system
    # 免责规则仍由统一常量注入
    assert DISCLAIMER in system
    # 证据使用纪律已追加，但三段协议本体未被改动
    assert "证据使用纪律" in system


# ---- 6. 入口守卫不变 ----


async def test_entry_guard_conditions_unchanged(monkeypatch):
    collected: list[dict] = []

    def spy(monitor):
        collected.append(monitor)
        raise AssertionError("守卫不通过时不应采集证据")

    monkeypatch.setattr(attribution_evidence, "collect_entry_evidence", spy)

    async with _client() as client:
        # 盈利 >= 5% → 400
        monkeypatch.setattr(
            monitor_router, "get_monitor", lambda _id: _monitor(pnl_pct=5.0)
        )
        resp = await client.post("/api/monitor/7/analyze")
        assert resp.status_code == 400
        assert "仅分析盈利低于 5% 的标的" in resp.text

        # LLM 未配置 → 400
        monkeypatch.setattr(monitor_router, "get_monitor", lambda _id: _monitor())
        monkeypatch.setattr(monitor_router, "resolve_llm_config", lambda: None)
        resp = await client.post("/api/monitor/7/analyze")
        assert resp.status_code == 400
        assert "LLM 未配置" in resp.text

    assert collected == []


# ---- 7. prompt 含历史胜率证据与免责 ----


def test_prompt_includes_historical_win_rate(monkeypatch):
    _patch_empty(monkeypatch)
    monkeypatch.setattr(
        attribution_evidence.signal_store,
        "outcome_summary",
        lambda kind, horizon=5, **k: {
            "samples": 120,
            "with_return": 100,
            "win_rate": 0.55,
            "avg_return_pct": 0.008,
            "avg_excess_pct": 0.003,
            "stop_hits": 10,
            "stop_known": 100,
            "target_hits": 20,
            "target_known": 100,
        },
    )

    evidence = attribution_evidence.collect_entry_evidence(_monitor())
    prompt = llm_prompts.build_attribution_prompt(_monitor(), evidence=evidence)

    assert evidence["history"]["win_rate"] == 0.55
    assert "历史胜率" in prompt
    assert "胜率 55.00%" in prompt
    assert "样本 120（已评估 100）" in prompt
    # 免责随证据块一起出现（历史统计免责 + 通用免责）
    assert DISCLAIMER in prompt


# ---- 8. 禁用词护栏 ----


def test_no_forbidden_words_in_prompt(monkeypatch):
    _patch_empty(monkeypatch)
    monkeypatch.setattr(
        attribution_evidence.kl_reader,
        "money_flow_snapshot",
        lambda codes, trade_date: {
            "sh.600000": {
                "trade_date": "2026-11-03",
                "main_net_inflow": 12345678.0,
                "main_net_inflow_rate": 0.032,
                "retail_net_inflow": -5000000.0,
                "main_streak_days": 2,
            }
        },
    )
    monkeypatch.setattr(
        attribution_evidence.kl_reader,
        "sector_daily",
        lambda *a, **k: [
            {
                "trade_date": "2026-11-03",
                "sector_type": "concept",
                "sector_code": "BK0995",
                "sector_name": "银行",
                "change_pct": 1.2,
                "net_inflow": 80000000.0,
            }
        ],
    )
    monkeypatch.setattr(
        attribution_evidence.stock_store,
        "list_sector_memberships",
        lambda *a, **k: {
            "sh.600000": [
                {"sector_type": "concept", "sector_code": "BK0995", "sector_name": "银行"}
            ]
        },
    )

    evidence = attribution_evidence.collect_entry_evidence(_monitor())
    prompt = llm_prompts.build_attribution_prompt(
        _monitor(),
        news=[{"title": "2026年年度报告", "source": "eastmoney"}],
        evidence=evidence,
    )

    assert_no_forbidden(prompt)
    assert_no_forbidden(llm_prompts.ATTRIBUTION_SYSTEM_PROMPT)


def test_structure_direction_unknown_is_not_sell():
    text = llm_prompts._structure_text(
        {"kl_type": "D", "bsp_type": "1", "is_buy": None, "bsp_date": "2026-12-10"}
    )
    assert "方向未知" in text
    assert "卖出" not in text


def test_structure_direction_accepts_non_bool_truthy():
    assert "买入" in llm_prompts._structure_text({"is_buy": 1, "bsp_date": "2026-12-10"})
    assert "卖出" in llm_prompts._structure_text({"is_buy": 0, "bsp_date": "2026-12-10"})


def test_history_text_marks_as_of_now():
    text = llm_prompts._history_text(
        {"kind": "bsp", "horizon": 5, "samples": 10, "win_rate": 0.5}
    )
    assert "统计截至当前" in text


def test_entry_day_maps_weekend_to_previous_session(monkeypatch):
    """周末建的监控：建仓日应归一到此前最近交易日，而不是在非交易日上取空。"""
    import pandas as pd

    from ChanAnalyse.DataAPI import IngestUtil

    class FakeCalendar:
        def date_to_session(self, value, direction="next"):
            assert direction == "previous"
            return pd.Timestamp("2026-12-11")

    monkeypatch.setattr(IngestUtil, "get_calendar", lambda: FakeCalendar())
    day = attribution_evidence._entry_day(
        {"monitor_start_time": "2026-12-12 10:00:00"}
    )
    assert day == "2026-12-11"


def test_structure_normalizes_db_enum_kl_type(monkeypatch):
    """监控写 K_DAY、bsp_index 存 D：归一后才能命中，结构证据不再恒空。"""
    seen: dict = {}

    def fake_get(code, kl_types=None):
        seen["kl_types"] = kl_types
        return [
            {
                "kl_type": "D",
                "bsp_type": "1",
                "is_buy": True,
                "bsp_date": "2026-12-10",
                "time_key": "2026-12-10 00:00:00",
                "price": 10.0,
            }
        ]

    monkeypatch.setattr(attribution_evidence.bsp_store, "get_bsp_by_code", fake_get)
    got = attribution_evidence._structure("sh.600000", "K_DAY", "2026-12-11")
    assert seen["kl_types"] == ["D"]
    assert got is not None and got["kl_type"] == "D"


def test_structure_keeps_canonical_kl_type(monkeypatch):
    seen: dict = {}

    def fake_get(code, kl_types=None):
        seen["kl_types"] = kl_types
        return []

    monkeypatch.setattr(attribution_evidence.bsp_store, "get_bsp_by_code", fake_get)
    attribution_evidence._structure("sh.600000", "30m", "2026-12-11")
    assert seen["kl_types"] == ["30m"]
