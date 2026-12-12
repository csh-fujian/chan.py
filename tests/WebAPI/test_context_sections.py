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

_BASE_MS = 1700000000000


def _ts(offset: int) -> str:
    """生产格式化函数 + 毫秒偏移：期望值不绑定本机时区（CI 通常是 UTC）。"""
    return chan_structure._fmt_ts(_BASE_MS + offset)


# 重构前（Task 6 之后）用 _fake_chan() 捕获的逐字输出；仅时间戳按生产格式化
# 函数动态渲染（避免绑定 UTC+8），其余文本保持字面量。
_EXPECTED = "\n".join([
    '【缠论结构上下文】标的 sz.000001 周期 1d（自动注入的最近片段，仅作分析参考；「未确认」为动态未完成结构）',
    '一、最近K线（OHLC 摘要）:',
    f"  {_ts(300_000)} O=15.0 H=15.5 L=14.8 C=15.2 V=1005 额=123456789.0 换手=3.25",
    f"  {_ts(360_000)} O=16.0 H=16.5 L=15.8 C=16.2 V=1006 额=5000.0",
    f"  {_ts(420_000)} O=17.0 H=17.5 L=16.8 C=17.2 V=1007",
    f"  {_ts(480_000)} O=18.0 H=18.5 L=17.8 C=18.2 V=1008",
    f"  {_ts(540_000)} O=19.0 H=19.5 L=18.8 C=19.2 V=1009",
    f"  {_ts(600_000)} O=20.0 H=20.5 L=19.8 C=20.2 V=1010",
    f"  {_ts(660_000)} O=21.0 H=21.5 L=20.8 C=21.2 V=1011",
    f"  {_ts(720_000)} O=22.0 H=22.5 L=21.8 C=22.2 V=1012",
    f"  {_ts(780_000)} O=23.0 H=23.5 L=22.8 C=23.2 V=1013",
    f"  {_ts(840_000)} O=24.0 H=24.5 L=23.8 C=24.2 V=1014",
    f"  {_ts(900_000)} O=25.0 H=25.5 L=24.8 C=25.2 V=1015",
    f"  {_ts(960_000)} O=26.0 H=26.5 L=25.8 C=26.2 V=1016",
    f"  {_ts(1_020_000)} O=27.0 H=27.5 L=26.8 C=27.2 V=1017",
    f"  {_ts(1_080_000)} O=28.0 H=28.5 L=27.8 C=28.2 V=1018",
    f"  {_ts(1_140_000)} O=29.0 H=29.5 L=28.8 C=29.2 V=1019",
    f"  {_ts(1_200_000)} O=30.0 H=30.5 L=29.8 C=30.2 V=1020",
    f"  {_ts(1_260_000)} O=31.0 H=31.5 L=30.8 C=31.2 V=1021",
    f"  {_ts(1_320_000)} O=32.0 H=32.5 L=31.8 C=32.2 V=1022",
    f"  {_ts(1_380_000)} O=33.0 H=33.5 L=32.8 C=33.2 V=1023",
    f"  {_ts(1_440_000)} O=34.0 H=34.5 L=33.8 C=34.2 V=1024",
    '二、笔:',
    f"  1. up {_ts(14_400_000)} 12.0 → {_ts(21_600_000)} 12.5 ",
    f"  2. down {_ts(21_600_000)} 13.0 → {_ts(28_800_000)} 13.5 （未确认）",
    f"  3. up {_ts(28_800_000)} 14.0 → {_ts(36_000_000)} 14.5 ",
    f"  4. down {_ts(36_000_000)} 15.0 → {_ts(43_200_000)} 15.5 ",
    f"  5. up {_ts(43_200_000)} 16.0 → {_ts(50_400_000)} 16.5 （未确认）",
    f"  6. down {_ts(50_400_000)} 17.0 → {_ts(57_600_000)} 17.5 ",
    f"  7. up {_ts(57_600_000)} 18.0 → {_ts(64_800_000)} 18.5 ",
    f"  8. down {_ts(64_800_000)} 19.0 → {_ts(72_000_000)} 19.5 （未确认）",
    f"  9. up {_ts(72_000_000)} 20.0 → {_ts(79_200_000)} 20.5 ",
    f"  10. down {_ts(79_200_000)} 21.0 → {_ts(86_400_000)} 21.5 ",
    '三、线段:',
    f"  1. up {_ts(172_800_000)} 12.0 → {_ts(259_200_000)} 13.0 ",
    f"  2. down {_ts(259_200_000)} 13.0 → {_ts(345_600_000)} 14.0 （未确认）",
    f"  3. up {_ts(345_600_000)} 14.0 → {_ts(432_000_000)} 15.0 ",
    '四、笔中枢:',
    f"  1. [{_ts(172_800_000)} → {_ts(259_200_000)}] ZG=12.6 ZD=12.0 中枢=12.3",
    f"  2. [{_ts(259_200_000)} → {_ts(345_600_000)}] ZG=13.6 ZD=13.0 中枢=13.3",
    f"  3. [{_ts(345_600_000)} → {_ts(432_000_000)}] ZG=14.6 ZD=14.0 中枢=14.3",
    '五、线段中枢:',
    f"  1. [{_ts(864_000_000)} → {_ts(950_400_000)}] ZG=10.6 ZD=10.0 中枢=10.3",
    f"  2. [{_ts(950_400_000)} → {_ts(1_036_800_000)}] ZG=11.6 ZD=11.0 中枢=11.3",
    '六、买卖点:',
    f"  1. 买 1/1p @{_ts(7_200_000)} 价格=12.0",
    f"  2. 卖  @{_ts(10_800_000)} 价格=13.0",
    f"  3. 买 1/1p @{_ts(14_400_000)} 价格=14.0",
    f"  4. 卖  @{_ts(18_000_000)} 价格=15.0",
    f"  5. 买 1/1p @{_ts(21_600_000)} 价格=16.0",
])


# 两根保留期内的 K 线带 Task 6 字段：一根齐全，一根只有成交额（钉住省略行为）。
_EXTRA_KLINE_FIELDS = {
    5: {"turnover": 123456789.0, "turnover_rate": 3.25},
    6: {"turnover": 5000.0},
}


def _fake_chan(base_ms: int = _BASE_MS) -> dict:
    """足量结构数据：验证六段顺序、裁剪上限、Task 6 字段与逐字格式。"""
    klines = [
        {
            "timestamp": base_ms + i * 60_000,
            "open": 10.0 + i,
            "high": 10.5 + i,
            "low": 9.8 + i,
            "close": 10.2 + i,
            "volume": 1000 + i,
            **_EXTRA_KLINE_FIELDS.get(i, {}),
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
    monkeypatch.setattr(
        chan_structure, "get_serialized_chan", lambda code, period, **kwargs: data
    )


def _use_sections(monkeypatch, sections: list[ContextSection]) -> None:
    monkeypatch.setattr(chan_structure, "SECTIONS", sections)


def test_default_sections_match_current_output(monkeypatch):
    """默认 6 段输出与 Task 6 完成后（重构前）逐字一致。"""
    _use_data(monkeypatch, _fake_chan())

    # 基准本身必须覆盖 Task 6 字段：一根两字段齐全，一根只带成交额。
    assert "额=123456789.0 换手=3.25" in _EXPECTED
    assert "V=1006 额=5000.0\n" in _EXPECTED

    assert chan_structure.build_structure_context("sz.000001", "1d") == _EXPECTED


def test_agent_context_requests_trade_metrics(monkeypatch):
    """agent 链路必须显式开启 turnover/turnover_rate（/api/klines 走默认关）。"""
    seen: dict = {}

    def fake(code, period, **kwargs):
        seen.update(kwargs)
        return _fake_chan()

    monkeypatch.setattr(chan_structure, "get_serialized_chan", fake)

    chan_structure.build_structure_context("sz.000001", "1d")

    assert seen.get("with_trade_metrics") is True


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
    # 总预算独立于各段预算之和；压到 20 字符验证优先级裁剪
    monkeypatch.setattr(chan_structure, "TOTAL_BUDGET_CHARS", 20)
    # 每段预算 8 字符；三段各 10 字符 → 先截到 8，第三段（8+8+8>20）被丢弃。
    _use_sections(monkeypatch, [
        ContextSection("low", 8, 10, lambda ctx: "低" * 10),
        ContextSection("high", 8, 30, lambda ctx: "高" * 10),
        ContextSection("mid", 8, 20, lambda ctx: "中" * 10),
    ])

    result = chan_structure.build_structure_context("sz.000001")

    assert "高" in result and "中" in result
    assert "低" not in result
    assert result.index("高") < result.index("中")


def test_section_over_own_budget_is_truncated_but_kept(monkeypatch):
    """单段超过自身预算：截断并标记，但整段不会消失。"""
    _use_data(monkeypatch, {})
    _use_sections(monkeypatch, [
        ContextSection("long", 8, 10, lambda ctx: "甲" * 100),
    ])

    result = chan_structure.build_structure_context("sz.000001")

    body = result.split("\n", 1)[1]
    assert body.startswith("甲")
    assert "已截断" in body
    assert len(body) <= 8


def test_first_section_over_total_budget_is_still_kept(monkeypatch):
    """首段超过总预算：按总预算截断后保留，绝不返回空串。"""
    _use_data(monkeypatch, {})
    monkeypatch.setattr(chan_structure, "TOTAL_BUDGET_CHARS", 20)
    _use_sections(monkeypatch, [
        ContextSection("only", 1000, 10, lambda ctx: "乙" * 500),
    ])

    result = chan_structure.build_structure_context("sz.000001")

    body = result.split("\n", 1)[1]
    assert result.startswith("【缠论结构上下文】")
    assert body.startswith("乙")
    assert "已截断" in body
    assert len(body) <= 20
