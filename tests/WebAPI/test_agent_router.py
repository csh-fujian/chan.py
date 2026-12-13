# -*- coding: utf-8 -*-
"""Agent 路由对 Phase 6.3 的接线（不调 LLM）。

`analysis` agent 在 ``AGENTS`` 里注册后，路由器还必须「选得到」它：
- 提示词的可选 agent / 判定要点 / JSON 枚举要包含 analysis；
- LLM 失败时的确定性关键词兜底要能命中显式「综合分析」；
- 普通「分析/看一下」仍保持 structure，避免改变既有默认行为。
"""

from __future__ import annotations

from WebAPI.agents import router


def test_route_prompt_lists_analysis_agent():
    assert "analysis" in router._ROUTE_SYSTEM
    assert "综合分析" in router._ROUTE_SYSTEM
    assert "analysis" in router._JSON_INSTRUCTION
    assert "analysis" in str(router._ROUTE_TOOL["function"]["parameters"]["properties"]["agent_key"]["enum"])


def test_keyword_fallback_routes_explicit_analysis():
    result = router._keyword_fallback("600000 做一次综合分析", None, None)
    assert result.agent_key == "analysis"


def test_keyword_fallback_keeps_plain_analysis_as_structure():
    result = router._keyword_fallback("600000 现在什么结构", None, None)
    assert result.agent_key == "structure"


def test_keyword_fallback_keeps_generic_look_as_structure():
    result = router._keyword_fallback("看下平安银行", None, None)
    assert result.agent_key == "structure"


def test_keyword_fallback_prefers_explicit_analysis_over_today():
    """「今天 + 综合分析」应走 analysis，不能被「今天」抢成 market。"""
    result = router._keyword_fallback("今天 600000 综合分析", None, None)
    assert result.agent_key == "analysis"
