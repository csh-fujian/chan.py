# -*- coding: utf-8 -*-
"""``WebAPI.disclaimer`` 契约与回归保护。

第 1/2/4 个用例是改造前的回归保护：常量值必须与旧字面量**逐字相同**，
且推送渲染输出（含 ``Debug/test_push_renderer.py`` 的期望串）不变。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from WebAPI import bsp_grade, disclaimer, llm_prompts
from WebAPI.agents import registry
from WebAPI.agents.tools import signal_outcome
from WebAPI.wecom.pushers import common

# 改造前写死在三处的字面量（测试内独立硬编码，避免自证）。
_LEGACY_DISCLAIMER = "证据充分度，不构成投资建议"
_LEGACY_HISTORICAL = "以上为历史统计，不构成投资建议。"


def test_disclaimer_value_matches_legacy_literal():
    """回归保护：DISCLAIMER 与 bsp_grade / push 旧字面量逐字一致。"""
    assert disclaimer.DISCLAIMER == _LEGACY_DISCLAIMER
    assert bsp_grade.DISCLAIMER == _LEGACY_DISCLAIMER
    assert common.DISCLAIMER == _LEGACY_DISCLAIMER


def test_historical_disclaimer_value_matches_legacy_literal():
    """回归保护：HISTORICAL_DISCLAIMER 与 signal_outcome 旧字面量逐字一致。"""
    assert disclaimer.HISTORICAL_DISCLAIMER == _LEGACY_HISTORICAL
    assert signal_outcome._DISCLAIMER == _LEGACY_HISTORICAL
    assert signal_outcome._NO_DATA_TEXT.endswith(_LEGACY_HISTORICAL)


def test_three_legacy_sites_reference_constant():
    """三处旧字面量已改为引用统一常量（同一对象），不再是独立字面量。"""
    assert bsp_grade.DISCLAIMER is disclaimer.DISCLAIMER
    assert common.DISCLAIMER is disclaimer.DISCLAIMER
    assert signal_outcome._DISCLAIMER is disclaimer.HISTORICAL_DISCLAIMER


def test_push_renderer_output_unchanged():
    """回归保护：推送收尾仍输出旧串，冒烟脚本的期望串未被改动。"""
    text, skip = common.finish("**📊 测试 · 12-12**", ["**自选异动**\n• 测试(000001) +1.00%"])
    assert skip is None
    assert text is not None
    assert text.endswith(_LEGACY_DISCLAIMER)
    assert text.splitlines()[-1] == _LEGACY_DISCLAIMER

    # 冒烟脚本本身写死了该串（前端/文档同源），必须保持逐字不变。
    smoke = Path(__file__).resolve().parents[2] / "Debug" / "test_push_renderer.py"
    source = smoke.read_text(encoding="utf-8")
    assert 'DISCLAIMER = "%s"' % _LEGACY_DISCLAIMER in source
    assert source.count("assert DISCLAIMER in md") >= 3


def test_forbidden_words_include_national_team():
    """最高风险归因词「国家队」在代码级护栏中，禁用词表完整。"""
    assert isinstance(disclaimer.FORBIDDEN_WORDS, tuple)
    assert "国家队" in disclaimer.FORBIDDEN_WORDS
    for word in ("推荐买入", "满仓", "必涨", "稳赚"):
        assert word in disclaimer.FORBIDDEN_WORDS


def test_llm_prompts_contain_disclaimer():
    """三个 LLM system prompt 末尾都追加了免责句。"""
    rule_tail = "「%s」。" % _LEGACY_DISCLAIMER
    for prompt in (
        llm_prompts.DEFAULT_SYSTEM_PROMPT,
        llm_prompts.ATTRIBUTION_SYSTEM_PROMPT,
        llm_prompts.REVIEW_SYSTEM_PROMPT,
    ):
        assert _LEGACY_DISCLAIMER in prompt
        assert prompt.rstrip().endswith(rule_tail)


def test_agent_discipline_mentions_disclaimer():
    """agent 公共纪律追加了「每条结论附免责声明」的要求。"""
    assert _LEGACY_DISCLAIMER in registry._DISCIPLINE
    assert "免责" in registry._DISCIPLINE
    for spec in registry.AGENTS.values():
        assert _LEGACY_DISCLAIMER in spec.default_prompt


def test_assert_no_forbidden_raises_on_hit():
    """命中禁用词即抛；干净文本不抛。"""
    with pytest.raises(ValueError) as exc:
        disclaimer.assert_no_forbidden("建议推荐买入并满仓")
    message = str(exc.value)
    assert "推荐买入" in message and "满仓" in message

    assert disclaimer.assert_no_forbidden("证据充分度，不构成投资建议") is None
    assert disclaimer.assert_no_forbidden("") is None
