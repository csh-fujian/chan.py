# -*- coding: utf-8 -*-
"""Phase 3 Task 3.6：情绪 / 资金 / 板块排行三个 Agent 工具契约。

全部用假数据，不触网、不连 PG；PG 用例只验证「不可用也不抛」。
"""

from __future__ import annotations

import inspect

from WebAPI.agents import registry, runner
from WebAPI.agents.tools import sentiment as tool

_NEW_TOOLS = ("get_market_sentiment", "get_money_flow", "get_sector_ranking")


def _event(**over) -> dict:
    event = {
        "id": 1,
        "kind": "market_sentiment",
        "trade_date": "2026-12-11",
        "verdict": "升温",
        "score": 72,
        "qual": "较强",
        "axes_json": {
            "indicators": {
                "limit_up_count": 57,
                "limit_down_count": 6,
                "max_streak": 5,
                "broken_rate": 0.208333,
                "seal_ratio_mean": 28.13,
            },
            "samples": 44,
        },
        "evidence_json": {"window": {"samples": 44}},
    }
    event.update(over)
    return event


def _money_rows(n: int = 3) -> list[dict]:
    return [
        {
            "trade_date": f"2026-12-{day:02d}",
            "main_net_inflow": 1.0e8,
            "retail_net_inflow": -4.0e7,
            "net_inflow_rate": 1.5,
            "main_streak_days": day,
        }
        for day in range(9, 9 + n)
    ]


def _sector_rows(n: int = 3, name: str = "测试板块") -> list[dict]:
    return [
        {
            "trade_date": "2026-12-11",
            "sector_type": "concept",
            "sector_code": f"BK{index:04d}",
            "sector_name": f"{name}{index}",
            "change_pct": 1.0 * (n - index),
            "net_inflow": 1.0e8 * (n - index),
            "net_inflow_rate": 2.0 * (n - index),
        }
        for index in range(n)
    ]


# ---------------------------------------------------------------------------
# 注册四张表 + Schema 约束
# ---------------------------------------------------------------------------


def test_tool_registered_in_all_four_tables():
    for name in _NEW_TOOLS:
        assert name in registry.TOOL_SPECS, f"{name} 未注册 TOOL_SPECS"
        assert name in runner.TOOL_FUNCS, f"{name} 未注册 TOOL_FUNCS"
        assert registry.TOOL_MIN_ROLE[name] == "viewer"

    assert set(_NEW_TOOLS) <= set(registry.AGENTS["market"].tools)
    assert {"get_market_sentiment", "get_money_flow"} <= set(
        registry.AGENTS["structure"].tools
    )


def test_user_role_absent_from_schema_properties():
    for name in _NEW_TOOLS:
        properties = registry.TOOL_SPECS[name]["function"]["parameters"][
            "properties"
        ]
        assert "user_role" not in properties


def test_tool_min_role_is_viewer():
    for name in _NEW_TOOLS:
        assert registry.TOOL_MIN_ROLE[name] == "viewer"


def test_market_sentiment_schema_exposes_date_param():
    """工具参数名与函数签名一致（runner 按签名注入，名字不一致会被丢弃）。"""
    properties = registry.TOOL_SPECS["get_market_sentiment"]["function"]["parameters"][
        "properties"
    ]
    assert set(properties) == {"date"}
    assert "date" in inspect.signature(tool.get_market_sentiment).parameters


def test_tools_listed_in_agent_prompts():
    structure_prompt = registry.AGENTS["structure"].default_prompt
    market_prompt = registry.AGENTS["market"].default_prompt
    assert "get_market_sentiment" in structure_prompt
    assert "get_money_flow" in structure_prompt
    for name in _NEW_TOOLS:
        assert name in market_prompt, f"market 提示词未提 {name}"


def test_discipline_mentions_state_judgment():
    assert "状态判定" in registry.AGENTS["market"].default_prompt
    assert "不构成投资建议" in registry.AGENTS["market"].default_prompt


# ---------------------------------------------------------------------------
# get_market_sentiment
# ---------------------------------------------------------------------------


def test_market_sentiment_formats_state(monkeypatch):
    monkeypatch.setattr(
        tool,
        "_sentiment_event",
        lambda date_text: _event(),
    )

    text = tool.get_market_sentiment()

    assert "状态：升温（证据强度 72·较强）" in text
    assert "涨停 57" in text
    assert "炸板率 20.8%" in text
    assert "滚动窗口样本：44" in text
    assert "不是涨跌预测" in text


def test_market_sentiment_sample_insufficient(monkeypatch):
    monkeypatch.setattr(
        tool,
        "_sentiment_event",
        lambda date_text: _event(
            verdict="样本不足",
            score=None,
            qual=None,
            evidence_json={"window": {"samples": 12}},
        ),
    )

    text = tool.get_market_sentiment()

    assert "样本不足（已积累 12 个交易日）" in text


def test_invalid_date_returns_guidance(monkeypatch):
    text = tool.get_market_sentiment("2026/12/11")

    assert "YYYY-MM-DD" in text
    assert "暂无" not in text.split("\n")[0]


# ---------------------------------------------------------------------------
# get_money_flow
# ---------------------------------------------------------------------------


def test_money_flow_formats_rows(monkeypatch):
    monkeypatch.setattr(
        tool.kl_reader, "money_flow", lambda code, days=60: _money_rows(3)
    )

    text = tool.get_money_flow("600519", days=3)

    assert "【个股资金流】sh.600519" in text
    assert "主力净流入" in text
    assert "+1.00亿" in text
    assert "连续主力净流入天数：11" in text


def test_invalid_days_is_clamped(monkeypatch):
    seen: list[int] = []

    def fake(code, days=60):
        seen.append(days)
        return _money_rows(2)

    monkeypatch.setattr(tool.kl_reader, "money_flow", fake)

    tool.get_money_flow("600519", days=999)
    tool.get_money_flow("600519", days=0)

    assert seen == [60, 20]


def test_invalid_code_returns_guidance():
    text = tool.get_money_flow("不是代码")

    assert "无法识别股票代码" in text


def test_missing_code_returns_guidance_not_type_error():
    """review m8：LLM 漏传 code 时返回引导文案，不能抛 TypeError。"""
    text = tool.get_money_flow()

    assert "无法识别股票代码" in text
    assert "不构成投资建议" in text


# ---------------------------------------------------------------------------
# get_sector_ranking
# ---------------------------------------------------------------------------


def test_sector_ranking_sorted_desc(monkeypatch):
    monkeypatch.setattr(
        tool, "_latest_sector_rows", lambda: ("2026-12-11", _sector_rows(3))
    )

    text = tool.get_sector_ranking("change", limit=2)

    lines = [line for line in text.splitlines() if line.startswith(("1 |", "2 |"))]
    assert len(lines) == 2
    assert "测试板块0" in lines[0]
    assert "测试板块1" in lines[1]


def test_invalid_kind_returns_guidance(monkeypatch):
    text = tool.get_sector_ranking("volume", limit=5)

    assert "不支持的排行方式" in text
    assert "net_inflow_rate" in text


def test_sector_ranking_none_when_no_rows(monkeypatch):
    monkeypatch.setattr(tool, "_latest_sector_rows", lambda: ("", []))

    text = tool.get_sector_ranking()

    assert "暂无板块资金数据" in text


# ---------------------------------------------------------------------------
# 失败开放 / 长度 / 措辞
# ---------------------------------------------------------------------------


def test_no_data_returns_text_not_exception(monkeypatch):
    monkeypatch.setattr(
        tool.prediction_store,
        "list_events",
        lambda **kwargs: {"items": [], "total": 0},
    )
    monkeypatch.setattr(tool.kl_reader, "money_flow", lambda code, days=60: [])
    monkeypatch.setattr(
        tool.kl_reader, "sector_daily_range", lambda start, end, sector_type=None: []
    )

    assert "暂无情绪判定数据" in tool.get_market_sentiment()
    assert "暂无资金流数据" in tool.get_money_flow("600519")
    assert "暂无板块资金数据" in tool.get_sector_ranking()


def test_pg_down_returns_text_not_exception(monkeypatch):
    monkeypatch.setattr(tool.prediction_store, "_ensure_tables", lambda: None)
    monkeypatch.setattr(tool.prediction_store, "_get_pg_conn", lambda: None)

    text = tool.get_market_sentiment()

    assert "暂无情绪判定数据" in text
    assert "不构成投资建议" in text


def test_reader_exception_returns_text_not_exception(monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("duckdb locked")

    monkeypatch.setattr(tool.kl_reader, "money_flow", _boom)
    monkeypatch.setattr(tool.kl_reader, "sector_daily_range", _boom)

    assert "暂无资金流数据" in tool.get_money_flow("600519")
    assert "暂无板块资金数据" in tool.get_sector_ranking()


def test_result_within_8000_chars(monkeypatch):
    long_name = "很长的板块名称" * 40
    monkeypatch.setattr(
        tool,
        "_latest_sector_rows",
        lambda: ("2026-12-11", _sector_rows(60, name=long_name)),
    )

    text = tool.get_sector_ranking("net_inflow", limit=50)

    assert len(text) <= 8000
    assert text.endswith("不构成投资建议")


def test_output_has_disclaimer_and_no_advice_words(monkeypatch):
    monkeypatch.setattr(tool, "_sentiment_event", lambda date_text: _event())
    monkeypatch.setattr(
        tool.kl_reader, "money_flow", lambda code, days=60: _money_rows(3)
    )
    monkeypatch.setattr(
        tool, "_latest_sector_rows", lambda: ("2026-12-11", _sector_rows(3))
    )

    texts = [
        tool.get_market_sentiment(),
        tool.get_money_flow("600519"),
        tool.get_sector_ranking(),
    ]
    for text in texts:
        assert "不构成投资建议" in text
        for banned in ("推荐买入", "满仓", "必涨", "建议买入", "建议卖出"):
            assert banned not in text
