# -*- coding: utf-8 -*-
"""单元测试：query_recent_bsp 周期过滤、SQL 下推、输出标签与 _render_bsp 确认态。"""

from __future__ import annotations

import pytest

from WebAPI import bsp_store
from WebAPI.agents import registry
from WebAPI.agents.tools import chan_structure, market_scan


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("   ", ""),
        ("1d", "D"),
        ("D", "D"),
        ("d", "D"),
        ("day", "D"),
        ("日", "D"),
        ("日线", "D"),
        ("1w", "W"),
        ("W", "W"),
        ("周线", "W"),
        ("1M", "M"),
        ("M", "M"),
        ("month", "M"),
        ("月线", "M"),
        ("60m", "60m"),
        ("1h", "60m"),
        ("1小时", "60m"),
        ("30m", "30m"),
        ("30分钟", "30m"),
        ("15m", "15m"),
        ("5m", "5m"),
    ],
)
def test_normalize_bsp_period(raw: str, expected: str) -> None:
    assert market_scan._normalize_bsp_period(raw) == expected


def test_query_recent_bsp_invalid_period_no_query(monkeypatch) -> None:
    called = False

    def _fake_query(**kwargs):
        nonlocal called
        called = True
        return {"items": [], "total": 0}

    monkeypatch.setattr(bsp_store, "query_bsp", _fake_query)
    out = market_scan.query_recent_bsp(days=1, period="2h")
    assert not called
    assert "不支持的周期" in out
    assert "2h" in out


def test_query_recent_bsp_sql_pushdown(monkeypatch) -> None:
    captured: list[dict] = []

    def _fake_query(**kwargs):
        captured.append(kwargs)
        return {"items": [], "total": 0}

    monkeypatch.setattr(bsp_store, "query_bsp", _fake_query)

    out_empty = market_scan.query_recent_bsp(
        days=1,
        min_grade=65,
        bsp_type="1B",
        period="日线",
        is_sure=False,
    )
    assert len(captured) == 1
    kw = captured[0]
    assert kw["kl_type"] == "D"
    assert kw["grade_score_min"] == 65
    assert kw["bsp_types"] == ["1"]
    assert kw["is_buy"] is True
    assert kw["is_sure"] is False
    assert kw["sort_specs"] == [("bsp_time", "desc"), ("grade_score", "desc")]
    assert kw["page_size"] == 50
    assert "周期=D" in out_empty

    market_scan.query_recent_bsp(days=5, min_grade=0)
    assert captured[1]["kl_type"] == ""
    assert captured[1]["grade_score_min"] is None
    assert captured[1]["is_sure"] is None


def test_query_recent_bsp_output_period_time_and_total(monkeypatch) -> None:
    items = [
        {
            "code": "sh.600132",
            "name": "重庆啤酒",
            "kl_type": "5m",
            "bsp_date": "2026-12-21",
            "time_key": "2026-12-21 13:05:00",
            "bsp_type": "1",
            "is_buy": True,
            "grade_score": 70,
            "is_sure": False,
        },
        {
            "code": "sz.000898",
            "name": "鞍钢股份",
            "kl_type": "D",
            "bsp_date": "2026-12-21",
            "time_key": "2026-12-21 00:00:00",
            "bsp_type": "1",
            "is_buy": True,
            "grade_score": 70,
            "is_sure": True,
        },
    ]

    monkeypatch.setattr(
        bsp_store,
        "query_bsp",
        lambda **kwargs: {"items": items, "total": 128},
    )

    out = market_scan.query_recent_bsp(days=5, min_grade=65, is_buy=True)
    assert "共 128 条" in out
    assert "全周期" in out
    assert "1. [5m] sh.600132 重庆啤酒 2026-12-21 13:05 买1 分数=70 未确认" in out
    assert "2. [D] sz.000898 鞍钢股份 2026-12-21 买1 分数=70 已确认" in out
    assert "2026-12-21 00:00" not in out


def test_registry_schema_and_market_prompt() -> None:
    spec = registry.TOOL_SPECS["query_recent_bsp"]
    props = spec["function"]["parameters"]["properties"]
    assert "period" in props
    assert "is_sure" in props
    assert "user_role" not in props
    assert spec["function"]["parameters"]["required"] == []

    prompt = registry.AGENTS["market"].default_prompt
    assert "period" in prompt
    assert "days=1" in prompt


def test_render_bsp_sure_and_score() -> None:
    base_ms = 1700000000000
    ts_str = chan_structure._fmt_ts(base_ms)
    ctx = {
        "bsp": [
            {
                "is_buy": True,
                "types": ["1"],
                "t": base_ms,
                "v": 42.38,
                "is_sure": False,
                "grade": {"score": 70},
            },
            {
                "is_buy": True,
                "types": ["2"],
                "t": base_ms + 3600_000,
                "v": 50.38,
                "is_sure": True,
                "grade": {"score": 100},
            },
            {
                "is_buy": False,
                "types": ["3a"],
                "t": base_ms + 7200_000,
                "v": 55.0,
            },
        ]
    }
    rendered = chan_structure._render_bsp(ctx)
    assert rendered is not None
    lines = rendered.splitlines()
    assert lines[0] == "六、买卖点:"
    assert lines[1] == f"  1. 买 1 @{ts_str} 价格=42.38（未确认 评分=70）"
    assert lines[2] == f"  2. 买 2 @{chan_structure._fmt_ts(base_ms + 3600_000)} 价格=50.38（已确认 评分=100）"
    assert lines[3] == f"  3. 卖 3a @{chan_structure._fmt_ts(base_ms + 7200_000)} 价格=55.0"
