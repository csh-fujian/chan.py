# -*- coding: utf-8 -*-
"""`get_multi_level_structure` 工具契约：多周期拼接、失败开放与 8000 字符上限。

全部 mock ``build_structure_context``，不触 DuckDB。
"""

from __future__ import annotations

from WebAPI.agents import registry, runner
from WebAPI.agents.tools import multi_level


def _patch_context(monkeypatch, mapping: dict):
    """把 build_structure_context 换成按周期查表的假实现，并记录调用顺序。"""
    calls: list[tuple[str, str]] = []

    def fake(code: str, period: str | None = None) -> str:
        calls.append((code, period))
        value = mapping.get(period)
        if isinstance(value, Exception):
            raise value
        return value or ""

    monkeypatch.setattr(multi_level.chan_structure, "build_structure_context", fake)
    return calls


def test_returns_sections_for_each_period(monkeypatch):
    calls = _patch_context(
        monkeypatch,
        {"1d": "日线结构内容", "30m": "三十分钟结构内容", "5m": "五分钟结构内容"},
    )

    text = multi_level.get_multi_level_structure("sz.000001", ["1d", "30m", "5m"])

    assert "【周期 1d】" in text
    assert "日线结构内容" in text
    assert "【周期 30m】" in text
    assert "三十分钟结构内容" in text
    assert "【周期 5m】" in text
    assert "五分钟结构内容" in text
    assert "（该周期暂无数据）" not in text
    # 按用户给定周期顺序逐个取数
    assert calls == [("sz.000001", "1d"), ("sz.000001", "30m"), ("sz.000001", "5m")]


def test_skips_period_without_data(monkeypatch):
    _patch_context(
        monkeypatch,
        {
            "1d": "日线结构内容",
            "30m": "",  # 无数据
            "5m": RuntimeError("duckdb locked"),  # 取数异常也必须失败开放
        },
    )

    text = multi_level.get_multi_level_structure(
        "sz.000001", ["1d", "30m", "5m", "13m"]
    )

    # 有数据的周期不受影响
    assert "日线结构内容" in text
    # 无数据 / 异常的周期只丢自己，并逐周期注明
    assert "【周期 30m】" in text
    assert "【周期 5m】" in text
    assert text.count("（该周期暂无数据）") == 2
    # 未知周期给出明确提示而不是抛异常
    assert "不支持的周期" in text
    assert "13m" in text


def test_result_within_8000_chars(monkeypatch):
    _patch_context(monkeypatch, {period: "结" * 4000 for period in ("1d", "30m", "5m")})

    text = multi_level.get_multi_level_structure("sz.000001", ["1d", "30m", "5m"])

    assert len(text) <= 8000
    # 按周期顺序截断：靠前的周期保留，靠后的周期被裁掉
    assert "【周期 1d】" in text
    assert "【周期 5m】" not in text
    assert "已按周期顺序截断" in text


def test_tool_registered_in_specs_and_funcs():
    name = "get_multi_level_structure"

    spec = registry.TOOL_SPECS[name]
    assert spec["function"]["name"] == name
    assert spec["function"]["parameters"]["required"] == ["code", "periods"]
    assert "user_role" not in spec["function"]["parameters"]["properties"]

    assert runner.TOOL_FUNCS[name] is multi_level.get_multi_level_structure
    assert registry.TOOL_MIN_ROLE.get(name) == "viewer"
    assert name in registry.AGENTS["structure"].tools
    assert name in registry.AGENTS["market"].tools
