# -*- coding: utf-8 -*-
"""Phase 6 Task 6.3：单股综合分析 agent 的注册、提示词护栏与证据快照。"""

from __future__ import annotations

import json
from pathlib import Path

from WebAPI.agents import registry, runner
from WebAPI.agents.registry import AgentSpec
from WebAPI.disclaimer import DISCLAIMER, FORBIDDEN_WORDS, HISTORICAL_DISCLAIMER

_ANALYSIS_TOOLS = [
    "search_stock",
    "get_stock_analysis",
    "get_multi_level_structure",
    "query_signal_outcome",
    "get_market_sentiment",
    "get_money_flow",
    "get_sector_ranking",
]


def test_analysis_agent_registered():
    """AGENTS 新增 analysis：名称/工具白名单/最低角色符合 Task 6.3。"""
    assert "analysis" in registry.AGENTS
    spec = registry.AGENTS["analysis"]
    assert spec.key == "analysis"
    assert spec.name == "单股综合分析"
    assert spec.tools == _ANALYSIS_TOOLS
    assert spec.min_role == "viewer"


def test_analysis_agent_tools_are_all_readonly():
    """白名单全部是已注册的只读工具，没有任何写操作或交易员门槛。"""
    spec = registry.AGENTS["analysis"]
    assert set(spec.tools) <= set(registry.TOOL_SPECS)
    assert not {"add_watchlist", "remove_watchlist"} & set(spec.tools)
    for name in spec.tools:
        assert runner._required_role(spec, name) == "viewer"


def test_prompt_requires_evidence_citation():
    """提示词要求证据链叙述、数字标来源、历史胜率写 T+5/T+10、6 步内取齐。"""
    prompt = registry.AGENTS["analysis"].default_prompt
    assert "证据链" in prompt
    assert "来源" in prompt
    assert "get_stock_analysis" in prompt
    assert "T+5" in prompt and "T+10" in prompt
    assert "最多 6 步" in prompt
    assert "一次取尽量完整" in prompt


def test_prompt_contains_disclaimer_and_no_forbidden_words():
    """提示词带两档免责声明，且不含统一禁用词表中的任何词。"""
    prompt = registry.AGENTS["analysis"].default_prompt
    assert DISCLAIMER in prompt
    assert HISTORICAL_DISCLAIMER in prompt
    for word in FORBIDDEN_WORDS:
        assert word not in prompt


def test_evidence_snapshot_recorded(monkeypatch):
    """每次工具调用在 tool_calls 里留下「工具名 + 结果摘要 + 命中段标题」。"""
    steps = {"count": 0}

    def fake_chat_stream(messages, **kwargs):
        steps["count"] += 1
        if steps["count"] == 1:
            yield {"type": "text", "text": "先查资金。"}
            yield {
                "type": "done",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "name": "get_money_flow",
                        "arguments": json.dumps({"code": "sz.000001", "days": 5}),
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }
        else:
            yield {"type": "text", "text": "资金与历史胜率已核对。"}
            yield {
                "type": "done",
                "tool_calls": [],
                "usage": {"prompt_tokens": 5, "completion_tokens": 4},
            }

    monkeypatch.setattr(runner.llm_client, "chat_stream", fake_chat_stream)
    monkeypatch.setitem(
        runner.TOOL_FUNCS,
        "get_money_flow",
        lambda code="", days=5: (
            "【资金流】主力净流入：近5日 +1.00亿\n"
            "【历史胜率】T+5 胜率 60.00%"
        ),
    )

    spec = AgentSpec(
        key="analysis",
        name="单股综合分析",
        default_prompt="x",
        tools=["get_money_flow"],
        min_role="viewer",
    )
    result = runner.run_agent(
        spec,
        [{"role": "user", "content": "分析 sz.000001"}],
        "viewer",
        lambda _: None,
        timeout=5,
    )

    assert result.status == "ok"
    assert len(result.tool_calls) == 1
    meta = result.tool_calls[0]
    assert meta["name"] == "get_money_flow"
    assert meta["ok"] is True
    assert meta["chars"] > 0
    assert "主力净流入" in meta["summary"]
    assert "【资金流】" in meta["sections"]
    assert "【历史胜率】" in meta["sections"]


def test_debug_smoke_script_synced():
    """Debug 冒烟脚本的 AGENTS 键集合与 analysis 白名单已同步。"""
    source = (
        Path(__file__).resolve().parents[2] / "Debug" / "test_agent_tools.py"
    ).read_text(encoding="utf-8")
    assert (
        '{"structure", "analysis", "market", "monitor", "helper", "fallback"}'
        in source
    )
    assert "单股综合分析" in source
    assert "analysis 工具白名单不符" in source


def test_only_analysis_tool_enables_analysis_sections(monkeypatch):
    """分析段只由 get_stock_analysis 开启；普通结构工具不承担全股池因子成本。"""
    from WebAPI.agents.tools import chan_structure

    calls: dict[str, dict] = {}

    def fake_build(code, period, **kwargs):
        calls[code] = kwargs
        return "上下文"

    monkeypatch.setattr(chan_structure, "build_structure_context", fake_build)

    chan_structure.get_chan_structure("sz.000001")
    assert calls["sz.000001"].get("include_analysis") is None

    chan_structure.get_stock_analysis("sz.000001")
    assert calls["sz.000001"]["include_analysis"] is True


def test_analysis_tool_is_wired_in_runner():
    """runner 必须真的实现 get_stock_analysis（否则 agent 会拿到「工具尚未实现」）。"""
    from WebAPI.agents.tools import chan_structure

    assert "get_stock_analysis" in runner.TOOL_FUNCS
    assert runner.TOOL_FUNCS["get_stock_analysis"] is chan_structure.get_stock_analysis
