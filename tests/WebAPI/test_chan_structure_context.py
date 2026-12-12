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
from WebAPI.serializer import _serialize_klines, serialize_chan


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
    # agent 链路显式开启成交额/换手率（与 chan_structure 的调用一致）
    klines = _serialize_klines(_FakeKLList(klus), with_trade_metrics=True)
    monkeypatch.setattr(
        chan_structure,
        "get_serialized_chan",
        lambda code, period, **kwargs: {"klines": klines},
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


class _FakeCfg:
    b_conf = None


class _FakeBspList:
    config = _FakeCfg()

    def getSortedBspList(self):
        return []


class _FakeSerializedKLList:
    """serialize_chan 所需的最小 kl_list（只带 K 线，其余结构为空）。"""

    def __init__(self, klus):
        self._klus = klus
        self.bs_point_lst = _FakeBspList()
        self.seg_bs_point_lst = _FakeBspList()
        self.bi_list = []
        self.seg_list = []
        self.zs_list = []
        self.segzs_list = []

    def klu_iter(self):
        yield from self._klus


def test_serialize_chan_trade_metrics_opt_in():
    """默认（/api/klines 口径）不带 turnover/turnover_rate；显式开启才带。"""
    kl_list = _FakeSerializedKLList([_klu(2, 10.0, turnover=123456789.0, turnover_rate=3.25)])

    class _FakeChan:
        def __getitem__(self, _kl_type):
            return kl_list

    import inspect

    from ChanAnalyse.Common.CEnum import KL_TYPE

    # 默认值是 False —— /api/klines 与缓存保持瘦结构
    default = inspect.signature(serialize_chan).parameters["with_trade_metrics"].default
    assert default is False

    thin = serialize_chan(_FakeChan(), KL_TYPE.K_DAY)
    assert "turnover" not in thin["klines"][0]
    assert "turnover_rate" not in thin["klines"][0]

    rich = serialize_chan(_FakeChan(), KL_TYPE.K_DAY, with_trade_metrics=True)
    assert rich["klines"][0]["turnover"] == 123456789.0
    assert rich["klines"][0]["turnover_rate"] == 3.25


def test_cache_payload_strips_trade_metrics():
    """agent 链路写缓存前剥离成交额/换手率，/api/klines 缓存口径不变。"""
    from WebAPI.chan_service import _without_trade_metrics

    result = {
        "klines": [
            {
                "timestamp": 1,
                "open": 10.0,
                "close": 10.1,
                "turnover": 123456789.0,
                "turnover_rate": 3.25,
            }
        ],
        "bi": [],
    }

    thin = _without_trade_metrics(result)

    assert "turnover" not in thin["klines"][0]
    assert "turnover_rate" not in thin["klines"][0]
    assert thin["klines"][0]["close"] == 10.1
    # 返回给 agent 的原结果不受影响
    assert result["klines"][0]["turnover"] == 123456789.0
    # 空 K 线原样返回
    assert _without_trade_metrics({"klines": []}) == {"klines": []}
