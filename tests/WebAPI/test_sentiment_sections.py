# -*- coding: utf-8 -*-
"""Phase 3 Task 3.5：情绪 / 资金流可选上下文段。

默认输出（不传 ``extra_sections``）必须与既有 6 段逐字一致；新段只在显式
传入时渲染，priority 最低，且总长不挤占 ``TOTAL_BUDGET_CHARS``。
"""

from __future__ import annotations

import logging

from WebAPI.agents.tools import chan_structure
from WebAPI.agents.tools.chan_structure import ContextSection, OPTIONAL_SECTIONS

_BASE_MS = 1700000000000


def _chan_data() -> dict:
    """典型结构数据：各段都有内容但不超预算。"""
    klines = [
        {
            "timestamp": _BASE_MS + i * 60_000,
            "open": 10.0 + i,
            "high": 10.5 + i,
            "low": 9.8 + i,
            "close": 10.2 + i,
            "volume": 1000 + i,
        }
        for i in range(20)
    ]
    bi = [
        {
            "dir": "up" if i % 2 == 0 else "down",
            "begin": {"t": _BASE_MS + i * 7200_000, "v": 10.0 + i},
            "end": {"t": _BASE_MS + (i + 1) * 7200_000, "v": 10.5 + i},
            "is_sure": i % 3 != 0,
        }
        for i in range(10)
    ]
    seg = [
        {
            "dir": "up" if i % 2 == 0 else "down",
            "begin": {"t": _BASE_MS + i * 86400_000, "v": 10.0 + i},
            "end": {"t": _BASE_MS + (i + 1) * 86400_000, "v": 11.0 + i},
            "is_sure": i % 2 == 0,
        }
        for i in range(3)
    ]

    def _zs(prefix: int, n: int) -> list[dict]:
        return [
            {
                "begin_t": _BASE_MS + (prefix + i) * 86400_000,
                "end_t": _BASE_MS + (prefix + i + 1) * 86400_000,
                "high": 10.6 + i,
                "low": 10.0 + i,
                "mid": 10.3 + i,
            }
            for i in range(n)
        ]

    return {
        "klines": klines,
        "bi": bi,
        "seg": seg,
        "zs": _zs(0, 3),
        "seg_zs": _zs(10, 2),
        "bsp": [
            {
                "is_buy": i % 2 == 0,
                "types": ["1", "1p"] if i % 2 == 0 else [],
                "t": _BASE_MS + i * 3600_000,
                "v": 10.0 + i,
            }
            for i in range(5)
        ],
    }


def _use_data(monkeypatch, data: dict | None = None) -> None:
    monkeypatch.setattr(
        chan_structure,
        "get_serialized_chan",
        lambda code, period, **kwargs: data if data is not None else _chan_data(),
    )


def _sentiment(verdict="升温", samples=44) -> dict:
    indicators = {
        "limit_up_count": 57,
        "limit_down_count": 6,
        "max_streak": 5,
        "broken_rate": 0.208333,
        "seal_ratio_mean": 28.13,
    }
    return {
        "id": 1,
        "kind": "market_sentiment",
        "trade_date": "2026-12-11",
        "verdict": verdict,
        "score": 72 if verdict != "样本不足" else None,
        "qual": "较强" if verdict != "样本不足" else None,
        "axes_json": {"indicators": indicators, "samples": samples, "cycle": verdict},
        "evidence_json": {"window": {"samples": samples}},
    }


def _money_flow(rows: list[dict] | None = None) -> dict:
    return {"rows": rows if rows is not None else [
        {
            "trade_date": "2026-12-10",
            "main_net_inflow": 5.0e7,
            "retail_net_inflow": -2.0e7,
            "main_streak_days": 3,
        },
        {
            "trade_date": "2026-12-11",
            "main_net_inflow": 1.0e8,
            "retail_net_inflow": -4.0e7,
            "main_streak_days": 4,
        },
    ]}


def _patch_prefetch(monkeypatch, sentiment=None, money_flow=None):
    monkeypatch.setattr(
        chan_structure, "_prefetch_sentiment", lambda: sentiment
    )
    monkeypatch.setattr(
        chan_structure, "_prefetch_money_flow", lambda code: money_flow
    )


# ---------------------------------------------------------------------------
# 默认输出不变 + 新段渲染
# ---------------------------------------------------------------------------


def test_default_output_unchanged_without_extra_sections(monkeypatch):
    _use_data(monkeypatch)

    def _boom(*args, **kwargs):
        raise AssertionError("不传 extra_sections 时不得预取情绪/资金流")

    monkeypatch.setattr(chan_structure, "_prefetch_sentiment", _boom)
    monkeypatch.setattr(chan_structure, "_prefetch_money_flow", _boom)

    context = chan_structure.build_structure_context("sz.000001", "1d")

    assert context.startswith("【缠论结构上下文】标的 sz.000001 周期 1d")
    assert "【市场情绪】" not in context
    assert "【资金流】" not in context
    assert "六、买卖点:" in context


def test_extra_sections_are_rendered_when_provided(monkeypatch):
    _use_data(monkeypatch)
    _patch_prefetch(monkeypatch, _sentiment(), _money_flow())

    context = chan_structure.build_structure_context(
        "sz.000001", "1d", extra_sections=OPTIONAL_SECTIONS
    )

    assert "【市场情绪】" in context
    assert "状态：升温" in context
    assert "【资金流】" in context
    assert "主力净流入：近5日 +1.50亿" in context
    assert "连续主力净流入天数：4" in context


def test_missing_prefetch_key_skips_section(monkeypatch):
    _use_data(monkeypatch)
    _patch_prefetch(monkeypatch, None, None)

    context = chan_structure.build_structure_context(
        "sz.000001", "1d", extra_sections=OPTIONAL_SECTIONS
    )

    assert "【市场情绪】" not in context
    assert "【资金流】" not in context
    assert "六、买卖点:" in context


def test_section_raising_is_skipped(monkeypatch, caplog):
    _use_data(monkeypatch)
    _patch_prefetch(monkeypatch, _sentiment(), _money_flow())

    def _boom(ctx):
        raise RuntimeError("该段渲染失败")

    extra = [
        ContextSection("bad", 200, 6, _boom),
        ContextSection("good", 200, 4, lambda ctx: "【附加】好段"),
    ]
    with caplog.at_level(logging.ERROR, logger="agents.tools.chan_structure"):
        context = chan_structure.build_structure_context(
            "sz.000001", "1d", extra_sections=extra
        )

    assert "【附加】好段" in context
    assert "该段渲染失败" not in context
    assert any("bad" in record.getMessage() for record in caplog.records)


def test_new_sections_have_lowest_priority():
    lowest_structural = min(section.priority for section in chan_structure.SECTIONS)

    assert [section.name for section in OPTIONAL_SECTIONS] == [
        "sentiment",
        "money_flow",
    ]
    assert all(
        section.priority < lowest_structural for section in OPTIONAL_SECTIONS
    )


def test_six_plus_two_fits_within_total_budget(monkeypatch):
    _use_data(monkeypatch)
    _patch_prefetch(monkeypatch, _sentiment(), _money_flow())

    context = chan_structure.build_structure_context(
        "sz.000001", "1d", extra_sections=OPTIONAL_SECTIONS
    )

    # 两段都必须真的渲染出来（不是被预算裁掉）
    assert "【市场情绪】" in context and "【资金流】" in context
    assert len(context) < chan_structure.TOTAL_BUDGET_CHARS


def test_sentiment_section_shows_sample_insufficient_text(monkeypatch):
    _use_data(monkeypatch)
    _patch_prefetch(monkeypatch, _sentiment("样本不足", samples=12), None)

    context = chan_structure.build_structure_context(
        "sz.000001", "1d", extra_sections=OPTIONAL_SECTIONS
    )

    assert "情绪数据样本不足（已积累 12 个交易日），暂不判定。" in context


def test_money_flow_section_shows_no_data_text(monkeypatch):
    _use_data(monkeypatch)
    _patch_prefetch(monkeypatch, None, _money_flow(rows=[]))

    context = chan_structure.build_structure_context(
        "sz.000001", "1d", extra_sections=OPTIONAL_SECTIONS
    )

    assert "暂无资金流数据。" in context


def test_sections_contain_disclaimer_and_no_advice_words(monkeypatch):
    _use_data(monkeypatch)
    _patch_prefetch(monkeypatch, _sentiment(), _money_flow())

    context = chan_structure.build_structure_context(
        "sz.000001", "1d", extra_sections=OPTIONAL_SECTIONS
    )

    assert "不构成投资建议" in context
    for banned in ("推荐买入", "满仓", "必涨", "建议买入"):
        assert banned not in context


def test_agent_chain_passes_extra_sections(monkeypatch):
    captured: dict = {}

    def fake(code, period=None, **kwargs):
        captured["code"] = code
        captured["period"] = period
        captured.update(kwargs)
        return "结构内容"

    monkeypatch.setattr(chan_structure, "build_structure_context", fake)

    assert chan_structure.get_chan_structure("sz.000001") == "结构内容"
    assert captured["extra_sections"] is OPTIONAL_SECTIONS
