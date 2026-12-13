# -*- coding: utf-8 -*-
"""Phase 6 Task 6.3：sector / factor / outcome_stats 三个可选上下文段。

默认 6 段输出必须逐字不变；新段只在显式传 ``extra_sections`` 时渲染，
priority 低于结构段，预取失败整段跳过。
"""

from __future__ import annotations

from WebAPI.agents.tools import chan_structure
from WebAPI.agents.tools.chan_structure import ContextSection
from WebAPI.disclaimer import HISTORICAL_DISCLAIMER

_NEW_SECTIONS = ("sector", "factor", "outcome_stats")


def _section(name: str) -> ContextSection:
    return next(
        item for item in chan_structure.ANALYSIS_SECTIONS if item.name == name
    )


def _use_data(monkeypatch, data: dict) -> None:
    monkeypatch.setattr(
        chan_structure, "get_serialized_chan", lambda code, period, **kwargs: data
    )


def _render(monkeypatch, section: str, prefetch_attr: str, payload) -> str:
    monkeypatch.setattr(chan_structure, prefetch_attr, lambda *args, **kwargs: payload)
    _use_data(monkeypatch, {})
    return chan_structure.build_structure_context(
        "sz.000001", "1d", extra_sections=[_section(section)]
    )


def test_new_sections_are_optional_not_default():
    """新段只注册在可选段表，默认 SECTIONS 仍是原 6 段。"""
    default_names = [item.name for item in chan_structure.SECTIONS]
    assert default_names == ["klines", "bi", "seg", "zs", "seg_zs", "bsp"]

    optional = {item.name: item for item in chan_structure.ANALYSIS_SECTIONS}
    assert set(_NEW_SECTIONS) <= set(optional)
    assert set(optional) == set(_NEW_SECTIONS)

    structure_floor = min(item.priority for item in chan_structure.SECTIONS)
    for name in _NEW_SECTIONS:
        assert optional[name].priority < structure_floor
    assert chan_structure.TOTAL_BUDGET_CHARS == 4400


def test_agent_chain_enables_analysis_sections(monkeypatch):
    """只有 get_stock_analysis 开启分析段；普通结构工具不承担该成本。"""
    captured: dict = {}

    def fake(code, period=None, **kwargs):
        captured.update(kwargs)
        return "结构内容"

    monkeypatch.setattr(chan_structure, "build_structure_context", fake)

    assert chan_structure.get_chan_structure("sz.000001") == "结构内容"
    assert captured["extra_sections"] is chan_structure.OPTIONAL_SECTIONS
    assert captured.get("include_analysis") is None

    assert chan_structure.get_stock_analysis("sz.000001") == "结构内容"
    assert captured["extra_sections"] is chan_structure.OPTIONAL_SECTIONS
    assert captured["include_analysis"] is True


def test_default_sections_output_unchanged(monkeypatch):
    """不传 extra_sections 时不预取新数据，默认输出与 Phase 0 基准逐字一致。"""
    from .test_context_sections import _EXPECTED, _fake_chan

    def _boom(*args, **kwargs):
        raise AssertionError("默认输出不应预取 Phase 6.3 新段")

    for attr in ("_prefetch_sector", "_prefetch_factor", "_prefetch_outcome_stats"):
        monkeypatch.setattr(chan_structure, attr, _boom)
    _use_data(monkeypatch, _fake_chan())

    assert (
        chan_structure.build_structure_context("sz.000001", "1d") == _EXPECTED
    )


def test_outcome_stats_section_shows_win_rate(monkeypatch):
    """历史胜率段展示 T+5/T+10 胜率与平均超额，并附历史统计免责。"""
    payload = {
        "label": "买点 2",
        "horizons": {
            5: {
                "samples": 100,
                "with_return": 80,
                "win_rate": 0.625,
                "avg_excess_pct": 1.25,
            },
            10: {
                "samples": 90,
                "with_return": 70,
                "win_rate": 0.5,
                "avg_excess_pct": -0.3,
            },
        },
    }
    text = _render(
        monkeypatch, "outcome_stats", "_prefetch_outcome_stats", payload
    )

    assert "【历史胜率】买点 2" in text
    assert "T+5" in text and "T+10" in text
    assert "胜率 62.50%" in text
    assert "平均超额 +1.25%" in text
    assert "胜率 50.00%" in text
    assert "平均超额 -0.30%" in text
    assert HISTORICAL_DISCLAIMER in text


def test_sector_section_lists_membership_and_mainline(monkeypatch):
    """板块段展示行业/概念归属、板块涨幅/资金与主线判定。"""
    payload = {
        "trade_date": "2026-12-12",
        "entries": [
            {
                "sector_type": "gn",
                "sector_name": "半导体",
                "sector_code": "BK1036",
                "change_pct": 2.5,
                "net_inflow": 120000000.0,
                "mainline": "主线",
            },
            {
                "sector_type": "sw1",
                "sector_name": "电子",
                "sector_code": "",
                "change_pct": None,
                "net_inflow": None,
                "mainline": None,
            },
        ],
    }
    text = _render(monkeypatch, "sector", "_prefetch_sector", payload)

    assert "【板块归属】" in text
    assert "概念：半导体" in text
    assert "涨幅 +2.50%" in text
    assert "主力净流入 +1.20亿" in text
    assert "主线判定：主线" in text
    assert "申万一级：电子" in text
    assert "主线判定：暂无" in text
    assert "2026-12-12" in text


def test_factor_section_shows_value_and_percentile(monkeypatch):
    """因子段展示因子值与股池分位（0% 最低、100% 最高）。"""
    payload = {
        "trade_date": "2026-12-12",
        "scope": "pool",
        "pool_size": 100,
        "factors": {
            "mom20": {"value": 1.2345, "pct": 0.87},
            "vol20": {"value": 0.35, "pct": 0.12},
        },
    }
    text = _render(monkeypatch, "factor", "_prefetch_factor", payload)

    assert "【因子分位】" in text
    assert "股池 100 只" in text
    assert "mom20=1.2345" in text
    assert "分位 87.0%" in text
    assert "vol20=0.35" in text
    assert "分位 12.0%" in text


def test_prefetch_failure_skips_section(monkeypatch):
    """预取抛异常时该段整段跳过，不影响其他段/头部。"""
    def _boom(*args, **kwargs):
        raise RuntimeError("板块数据不可用")

    monkeypatch.setattr(chan_structure, "_prefetch_sector", _boom)
    _use_data(
        monkeypatch,
        {
            "klines": [
                {
                    "timestamp": 1700000000000,
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.8,
                    "close": 10.2,
                    "volume": 1000,
                }
            ]
        },
    )

    text = chan_structure.build_structure_context(
        "sz.000001", "1d", extra_sections=[_section("sector")]
    )

    assert text.startswith("【缠论结构上下文】")
    assert "【板块归属】" not in text
