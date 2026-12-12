# -*- coding: utf-8 -*-
"""AI 上下文分段注册表：默认输出回归、分段独立失败与预算裁剪。

回归基准是 **Task 6 完成后**的输出（K 线段已含成交额/换手），不是 Phase 0
之前的版本——基准由重构前的 ``build_structure_context`` 用同一 fake 数据捕获。
"""

from __future__ import annotations

import logging

from WebAPI.agents.tools import chan_structure
from WebAPI.agents.tools.chan_structure import ContextSection

_HEAD = (
    "【缠论结构上下文】标的 sz.000001 周期 1d"
    "（自动注入的最近片段，仅作分析参考；「未确认」为动态未完成结构）"
)

# 重构前（Task 6 之后）用 _fake_chan() 捕获的逐字输出。
_EXPECTED = "\n".join([
    '【缠论结构上下文】标的 sz.000001 周期 1d（自动注入的最近片段，仅作分析参考；「未确认」为动态未完成结构）',
    '一、最近K线（OHLC 摘要）:',
    '  2023-11-15 06:18 O=15.0 H=15.5 L=14.8 C=15.2 V=1005',
    '  2023-11-15 06:19 O=16.0 H=16.5 L=15.8 C=16.2 V=1006',
    '  2023-11-15 06:20 O=17.0 H=17.5 L=16.8 C=17.2 V=1007',
    '  2023-11-15 06:21 O=18.0 H=18.5 L=17.8 C=18.2 V=1008',
    '  2023-11-15 06:22 O=19.0 H=19.5 L=18.8 C=19.2 V=1009',
    '  2023-11-15 06:23 O=20.0 H=20.5 L=19.8 C=20.2 V=1010',
    '  2023-11-15 06:24 O=21.0 H=21.5 L=20.8 C=21.2 V=1011',
    '  2023-11-15 06:25 O=22.0 H=22.5 L=21.8 C=22.2 V=1012',
    '  2023-11-15 06:26 O=23.0 H=23.5 L=22.8 C=23.2 V=1013',
    '  2023-11-15 06:27 O=24.0 H=24.5 L=23.8 C=24.2 V=1014',
    '  2023-11-15 06:28 O=25.0 H=25.5 L=24.8 C=25.2 V=1015',
    '  2023-11-15 06:29 O=26.0 H=26.5 L=25.8 C=26.2 V=1016',
    '  2023-11-15 06:30 O=27.0 H=27.5 L=26.8 C=27.2 V=1017',
    '  2023-11-15 06:31 O=28.0 H=28.5 L=27.8 C=28.2 V=1018',
    '  2023-11-15 06:32 O=29.0 H=29.5 L=28.8 C=29.2 V=1019',
    '  2023-11-15 06:33 O=30.0 H=30.5 L=29.8 C=30.2 V=1020',
    '  2023-11-15 06:34 O=31.0 H=31.5 L=30.8 C=31.2 V=1021',
    '  2023-11-15 06:35 O=32.0 H=32.5 L=31.8 C=32.2 V=1022',
    '  2023-11-15 06:36 O=33.0 H=33.5 L=32.8 C=33.2 V=1023',
    '  2023-11-15 06:37 O=34.0 H=34.5 L=33.8 C=34.2 V=1024',
    '二、笔:',
    '  1. up 2023-11-15 10:13 12.0 → 2023-11-15 12:13 12.5 ',
    '  2. down 2023-11-15 12:13 13.0 → 2023-11-15 14:13 13.5 （未确认）',
    '  3. up 2023-11-15 14:13 14.0 → 2023-11-15 16:13 14.5 ',
    '  4. down 2023-11-15 16:13 15.0 → 2023-11-15 18:13 15.5 ',
    '  5. up 2023-11-15 18:13 16.0 → 2023-11-15 20:13 16.5 （未确认）',
    '  6. down 2023-11-15 20:13 17.0 → 2023-11-15 22:13 17.5 ',
    '  7. up 2023-11-15 22:13 18.0 → 2023-11-16 00:13 18.5 ',
    '  8. down 2023-11-16 00:13 19.0 → 2023-11-16 02:13 19.5 （未确认）',
    '  9. up 2023-11-16 02:13 20.0 → 2023-11-16 04:13 20.5 ',
    '  10. down 2023-11-16 04:13 21.0 → 2023-11-16 06:13 21.5 ',
    '三、线段:',
    '  1. up 2023-11-17 06:13 12.0 → 2023-11-18 06:13 13.0 ',
    '  2. down 2023-11-18 06:13 13.0 → 2023-11-19 06:13 14.0 （未确认）',
    '  3. up 2023-11-19 06:13 14.0 → 2023-11-20 06:13 15.0 ',
    '四、笔中枢:',
    '  1. [2023-11-17 06:13 → 2023-11-18 06:13] ZG=12.6 ZD=12.0 中枢=12.3',
    '  2. [2023-11-18 06:13 → 2023-11-19 06:13] ZG=13.6 ZD=13.0 中枢=13.3',
    '  3. [2023-11-19 06:13 → 2023-11-20 06:13] ZG=14.6 ZD=14.0 中枢=14.3',
    '五、线段中枢:',
    '  1. [2023-11-25 06:13 → 2023-11-26 06:13] ZG=10.6 ZD=10.0 中枢=10.3',
    '  2. [2023-11-26 06:13 → 2023-11-27 06:13] ZG=11.6 ZD=11.0 中枢=11.3',
    '六、买卖点:',
    '  1. 买 1/1p @2023-11-15 08:13 价格=12.0',
    '  2. 卖  @2023-11-15 09:13 价格=13.0',
    '  3. 买 1/1p @2023-11-15 10:13 价格=14.0',
    '  4. 卖  @2023-11-15 11:13 价格=15.0',
    '  5. 买 1/1p @2023-11-15 12:13 价格=16.0',
])


def _fake_chan(base_ms: int = 1700000000000) -> dict:
    """足量结构数据：验证六段顺序、裁剪上限与逐字格式。"""
    klines = [
        {
            "timestamp": base_ms + i * 60_000,
            "open": 10.0 + i,
            "high": 10.5 + i,
            "low": 9.8 + i,
            "close": 10.2 + i,
            "volume": 1000 + i,
        }
        for i in range(25)
    ]
    bi = [
        {
            "dir": "up" if i % 2 == 0 else "down",
            "begin": {"t": base_ms + i * 7200_000, "v": 10.0 + i},
            "end": {"t": base_ms + (i + 1) * 7200_000, "v": 10.5 + i},
            "is_sure": i % 3 != 0,
        }
        for i in range(12)
    ]
    seg = [
        {
            "dir": "up" if i % 2 == 0 else "down",
            "begin": {"t": base_ms + i * 86400_000, "v": 10.0 + i},
            "end": {"t": base_ms + (i + 1) * 86400_000, "v": 11.0 + i},
            "is_sure": i % 2 == 0,
        }
        for i in range(5)
    ]

    def _zs(prefix: int, n: int) -> list[dict]:
        return [
            {
                "begin_t": base_ms + (prefix + i) * 86400_000,
                "end_t": base_ms + (prefix + i + 1) * 86400_000,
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
        "zs": _zs(0, 5),
        "seg_zs": _zs(10, 2),
        "bsp": [
            {
                "is_buy": i % 2 == 0,
                "types": ["1", "1p"] if i % 2 == 0 else [],
                "t": base_ms + i * 3600_000,
                "v": 10.0 + i,
            }
            for i in range(7)
        ],
    }


def _use_data(monkeypatch, data: dict) -> None:
    monkeypatch.setattr(chan_structure, "get_serialized_chan", lambda code, period: data)


def _use_sections(monkeypatch, sections: list[ContextSection]) -> None:
    monkeypatch.setattr(chan_structure, "SECTIONS", sections)


def test_default_sections_match_current_output(monkeypatch):
    """默认 6 段输出与 Task 6 完成后（重构前）逐字一致。"""
    _use_data(monkeypatch, _fake_chan())

    assert chan_structure.build_structure_context("sz.000001", "1d") == _EXPECTED


def test_section_returning_none_is_skipped(monkeypatch):
    """render 返回 None 表示该段无内容：不占行、不影响其他段。"""
    _use_data(monkeypatch, {})
    _use_sections(monkeypatch, [
        ContextSection("first", 1000, 30, lambda ctx: "甲段"),
        ContextSection("empty", 1000, 20, lambda ctx: None),
        ContextSection("last", 1000, 10, lambda ctx: "乙段"),
    ])

    result = chan_structure.build_structure_context("sz.000001")

    assert result == _HEAD + "\n甲段\n乙段"


def test_section_raising_is_skipped_not_propagated(monkeypatch, caplog):
    """某段 render 抛异常只丢该段并记日志，其余段照常输出。"""
    _use_data(monkeypatch, {})

    def _boom(ctx):
        raise RuntimeError("该段取数失败")

    _use_sections(monkeypatch, [
        ContextSection("good-a", 1000, 30, lambda ctx: "甲段"),
        ContextSection("bad", 1000, 20, _boom),
        ContextSection("good-b", 1000, 10, lambda ctx: "乙段"),
    ])

    with caplog.at_level(logging.ERROR, logger="agents.tools.chan_structure"):
        result = chan_structure.build_structure_context("sz.000001")

    assert "甲段" in result and "乙段" in result
    assert "该段取数失败" not in result
    assert any("bad" in record.getMessage() for record in caplog.records)


def test_over_budget_truncates_by_priority(monkeypatch):
    """累计字符超总预算后停止追加：低优先级段被整体丢弃。"""
    _use_data(monkeypatch, {})
    # 每段预算 8 字符、总预算 24；三段各 10 字符 → 第三段超预算。
    _use_sections(monkeypatch, [
        ContextSection("low", 8, 10, lambda ctx: "低" * 10),
        ContextSection("high", 8, 30, lambda ctx: "高" * 10),
        ContextSection("mid", 8, 20, lambda ctx: "中" * 10),
    ])

    result = chan_structure.build_structure_context("sz.000001")

    assert "高" in result and "中" in result
    assert "低" not in result
    assert result.index("高") < result.index("中")
