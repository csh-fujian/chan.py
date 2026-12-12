"""LLM 结构上下文 K 线段：成交额与换手率。

走真实序列化链路验证——``CKLine_Unit.trade_info`` → ``_serialize_klines`` →
``build_structure_context``：数据存在即渲染 ``额``/``换手``，缺失（``None``）
则整段省略，绝不写 ``None``/伪造的 ``0``。全程不触网、不连 PG。
"""

from __future__ import annotations

from ChanAnalyse.Common.CEnum import DATA_FIELD
from ChanAnalyse.Common.CTime import CTime
from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit
from WebAPI.agents.tools import chan_structure
from WebAPI.serializer import _serialize_klines


class _FakeKLList:
    """只提供 ``_serialize_klines`` 消费的 ``klu_iter``。"""

    def __init__(self, klus):
        self._klus = klus

    def klu_iter(self):
        yield from self._klus


def _klu(day: int, close: float, *, turnover=None, turnover_rate=None) -> CKLine_Unit:
    """构造一根带可选成交额/换手率的日线 K 线。"""
    kl_dict = {
        DATA_FIELD.FIELD_TIME: CTime(2024, 1, day, 0, 0),
        DATA_FIELD.FIELD_OPEN: close - 0.1,
        DATA_FIELD.FIELD_HIGH: close + 0.2,
        DATA_FIELD.FIELD_LOW: close - 0.3,
        DATA_FIELD.FIELD_CLOSE: close,
        DATA_FIELD.FIELD_VOLUME: 1000.0,
    }
    if turnover is not None:
        kl_dict[DATA_FIELD.FIELD_TURNOVER] = turnover
    if turnover_rate is not None:
        kl_dict[DATA_FIELD.FIELD_TURNRATE] = turnover_rate
    return CKLine_Unit(kl_dict)


def _context(monkeypatch, klus) -> str:
    """用真实序列化结果替换计算链路，取结构上下文。"""
    klines = _serialize_klines(_FakeKLList(klus))
    monkeypatch.setattr(
        chan_structure,
        "get_serialized_chan",
        lambda code, period: {"klines": klines},
    )
    return chan_structure.build_structure_context("sz.000001", "1d")


def test_kline_section_includes_turnover_and_turnover_rate(monkeypatch):
    """K 线段每行渲染成交额与换手率数值。"""
    ctx = _context(
        monkeypatch,
        [_klu(2, 10.0, turnover=123456789.0, turnover_rate=3.25)],
    )

    assert "额=123456789.0" in ctx
    assert "换手=3.25" in ctx
    assert "None" not in ctx


def test_kline_section_omits_fields_when_null(monkeypatch):
    """缺失的成交额/换手率整段省略，不写 None，也不伪造 0。"""
    ctx = _context(
        monkeypatch,
        [
            _klu(2, 10.0),  # 两项都缺失
            _klu(3, 11.0, turnover=5000.0),  # 仅缺换手率
        ],
    )

    assert "额=5000.0" in ctx
    assert "换手" not in ctx
    assert "None" not in ctx
    assert "换手=0" not in ctx
