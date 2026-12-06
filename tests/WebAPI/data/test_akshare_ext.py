"""AkShare 提供者契约：列名映射、单位（成交量手→股）、排序与失败上抛。

所有用例 monkeypatch ``akshare`` 模块返回固定 DataFrame，不触网、不依赖
akshare 是否安装。
"""

from __future__ import annotations

import sys
import types
from datetime import date

import pandas as pd
import pytest

from WebAPI.data.base import ProviderError
from WebAPI.data.providers import akshare_ext


def _install(monkeypatch, **funcs):
    module = types.ModuleType("akshare")
    for name, func in funcs.items():
        setattr(module, name, func)
    monkeypatch.setitem(sys.modules, "akshare", module)
    return module


def _spot_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "代码": "000001",
                "名称": "平安银行",
                "最新价": 12.5,
                "昨收": 12.0,
                "今开": 12.1,
                "最高": 12.7,
                "最低": 11.9,
                "成交量": 123400,
                "成交额": 1_500_000.0,
                "涨跌幅": 4.16,
            },
            {
                "代码": "600000",
                "名称": "浦发银行",
                "最新价": "8.80",
                "昨收": 8.70,
                "今开": 8.75,
                "最高": 8.9,
                "最低": 8.6,
                "成交量": "555",
                "成交额": "48840.5",
                "涨跌幅": None,
            },
        ]
    )


def test_get_quotes_maps_requested_codes_in_akshare_units(monkeypatch):
    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _spot_frame(),
    )

    out = akshare_ext.AkshareProvider().get_quotes(
        ["sz.000001", "sh.600000", "sz.000002"]
    )

    assert set(out) == {"sz.000001", "sh.600000"}
    sz = out["sz.000001"]
    assert sz["code"] == "sz.000001"
    assert sz["name"] == "平安银行"
    assert sz["price"] == 12.5
    assert sz["pre_close"] == 12.0
    assert sz["open"] == 12.1
    assert sz["high"] == 12.7
    assert sz["low"] == 11.9
    # 成交量「手」→「股」；成交额已是元。
    assert sz["volume"] == 12_340_000.0
    assert sz["amount"] == 1_500_000.0
    # 涨跌幅优先用 AkShare 列；缺失时按现价/昨收计算。
    assert sz["change_pct"] == 4.16
    assert sz["provider"] == "akshare"
    assert isinstance(sz["as_of"], int) and sz["as_of"] > 0

    sh = out["sh.600000"]
    assert sh["price"] == 8.8
    assert sh["volume"] == 55_500.0
    assert sh["change_pct"] == pytest.approx(1.1494, rel=1e-3)


def test_get_quotes_returns_empty_when_no_code_matches(monkeypatch):
    _install(monkeypatch, stock_zh_a_spot_em=lambda: _spot_frame())

    assert akshare_ext.AkshareProvider().get_quotes(["sz.000002"]) == {}


def test_get_quotes_omits_zero_price(monkeypatch):
    """停牌/未开盘时最新价为 0：整条行情丢弃。"""
    frame = _spot_frame()
    frame.loc[0, "最新价"] = 0.0
    _install(monkeypatch, stock_zh_a_spot_em=lambda: frame)

    out = akshare_ext.AkshareProvider().get_quotes(
        ["sz.000001", "sh.600000"]
    )

    assert set(out) == {"sh.600000"}


def test_get_quotes_without_codes_does_not_call_akshare(monkeypatch):
    def boom():
        pytest.fail("空代码列表不应调用 akshare")

    _install(monkeypatch, stock_zh_a_spot_em=boom)

    assert akshare_ext.AkshareProvider().get_quotes([]) == {}


def test_get_quotes_wraps_akshare_error(monkeypatch):
    def boom():
        raise RuntimeError("gateway down")

    _install(monkeypatch, stock_zh_a_spot_em=boom)

    with pytest.raises(ProviderError) as excinfo:
        akshare_ext.AkshareProvider().get_quotes(["sz.000001"])

    assert excinfo.value.counts_for_breaker is True


def test_get_quotes_missing_columns_is_structural_error(monkeypatch):
    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: pd.DataFrame([{"foo": 1}]),
    )

    with pytest.raises(ProviderError) as excinfo:
        akshare_ext.AkshareProvider().get_quotes(["sz.000001"])

    assert excinfo.value.counts_for_breaker is True


def test_get_quotes_empty_frame_is_soft(monkeypatch):
    frame = pd.DataFrame(columns=["代码", "名称", "最新价"])
    _install(monkeypatch, stock_zh_a_spot_em=lambda: frame)

    assert akshare_ext.AkshareProvider().get_quotes(["sz.000001"]) == {}


def test_get_index_quotes_maps_columns(monkeypatch):
    frame = pd.DataFrame(
        [
            {
                "代码": "000001",
                "名称": "上证指数",
                "最新价": 3000.5,
                "涨跌幅": 0.85,
                "成交量": 123456,
                "成交额": 5.6e10,
                "昨收": 2975.2,
                "今开": 2980.0,
                "最高": 3010.0,
                "最低": 2970.0,
            }
        ]
    )
    captured: dict = {}

    def fake_index(symbol=None):
        captured["symbol"] = symbol
        return frame

    _install(monkeypatch, stock_zh_index_spot_em=fake_index)

    rows = akshare_ext.AkshareProvider().get_index_quotes()

    assert captured["symbol"] == "沪深重要指数"
    assert len(rows) == 1
    row = rows[0]
    assert row["code"] == "000001"
    assert row["name"] == "上证指数"
    assert row["price"] == 3000.5
    assert row["change_pct"] == 0.85
    assert row["volume"] == 12_345_600.0
    assert row["amount"] == 5.6e10
    assert row["provider"] == "akshare"


def test_get_sector_ranking_sorts_by_change_and_limits(monkeypatch):
    frame = pd.DataFrame(
        [
            {"板块名称": "银行", "板块代码": "BK0475", "涨跌幅": 1.2, "最新价": 1100.0},
            {"板块名称": "半导体", "板块代码": "BK1036", "涨跌幅": 3.5, "最新价": 2200.0},
            {"板块名称": "煤炭", "板块代码": "BK0437", "涨跌幅": -0.4, "最新价": 900.0},
        ]
    )
    _install(monkeypatch, stock_board_industry_name_em=lambda: frame)

    rows = akshare_ext.AkshareProvider().get_sector_ranking(limit=2)

    assert [row["name"] for row in rows] == ["半导体", "银行"]
    assert rows[0]["code"] == "BK1036"
    assert rows[0]["change_pct"] == 3.5
    assert rows[0]["price"] == 2200.0


def test_get_sector_ranking_wraps_error(monkeypatch):
    def boom():
        raise RuntimeError("push2 down")

    _install(monkeypatch, stock_board_industry_name_em=boom)

    with pytest.raises(ProviderError):
        akshare_ext.AkshareProvider().get_sector_ranking()


def test_get_limit_pool_passes_yyyymmdd_and_maps_rows(monkeypatch):
    frame = pd.DataFrame(
        [
            {
                "代码": "000001",
                "名称": "平安银行",
                "涨跌幅": 10.0,
                "最新价": 12.0,
                "成交额": 8.8e8,
                "换手率": 2.5,
                "封板资金": 3.3e8,
                "首次封板时间": "09:31:00",
                "最后封板时间": "14:55:00",
                "炸板次数": 1,
                "涨停统计": "3/2",
                "连板数": 3,
                "所属行业": "银行",
            }
        ]
    )
    captured: dict = {}

    def fake_pool(date=None):
        captured["date"] = date
        return frame

    _install(monkeypatch, stock_zt_pool_em=fake_pool)

    rows = akshare_ext.AkshareProvider().get_limit_pool(date(2026, 12, 5))

    assert captured["date"] == "20261205"
    assert len(rows) == 1
    row = rows[0]
    assert row["code"] == "000001"
    assert row["name"] == "平安银行"
    assert row["price"] == 12.0
    assert row["amount"] == 8.8e8
    assert row["streak"] == 3
    assert row["industry"] == "银行"


def test_get_limit_pool_accepts_iso_string_and_defaults_to_today(monkeypatch):
    seen: list[str] = []

    def fake_pool(date=None):
        seen.append(date)
        return pd.DataFrame()

    _install(monkeypatch, stock_zt_pool_em=fake_pool)
    provider = akshare_ext.AkshareProvider()

    provider.get_limit_pool("2026-12-05")
    provider.get_limit_pool()

    assert seen[0] == "20261205"
    assert len(seen[1]) == 8 and seen[1].isdigit()


def test_get_limit_pool_wraps_error(monkeypatch):
    def boom(date=None):
        raise RuntimeError("eastmoney down")

    _install(monkeypatch, stock_zt_pool_em=boom)

    with pytest.raises(ProviderError):
        akshare_ext.AkshareProvider().get_limit_pool()


def test_invalid_limit_pool_date_is_non_breaker_error():
    # 调用方输入校验失败：记录失败但不计入熔断。
    with pytest.raises(ProviderError) as excinfo:
        akshare_ext.AkshareProvider().get_limit_pool("2026-13")

    assert excinfo.value.counts_for_breaker is False


def test_get_index_quotes_missing_columns_is_structural_error(monkeypatch):
    frame = pd.DataFrame([{"名称": "上证指数"}])
    _install(monkeypatch, stock_zh_index_spot_em=lambda symbol=None: frame)

    with pytest.raises(ProviderError) as excinfo:
        akshare_ext.AkshareProvider().get_index_quotes()

    assert excinfo.value.counts_for_breaker is True


def test_get_index_quotes_empty_frame_is_soft(monkeypatch):
    frame = pd.DataFrame(columns=["代码", "名称", "最新价", "涨跌幅"])
    _install(monkeypatch, stock_zh_index_spot_em=lambda symbol=None: frame)

    assert akshare_ext.AkshareProvider().get_index_quotes() == []


def test_get_sector_ranking_missing_columns_is_structural_error(monkeypatch):
    frame = pd.DataFrame([{"foo": 1}])
    _install(monkeypatch, stock_board_industry_name_em=lambda: frame)

    with pytest.raises(ProviderError) as excinfo:
        akshare_ext.AkshareProvider().get_sector_ranking()

    assert excinfo.value.counts_for_breaker is True


def test_get_sector_ranking_empty_frame_is_soft(monkeypatch):
    frame = pd.DataFrame(columns=["板块名称", "板块代码", "涨跌幅"])
    _install(monkeypatch, stock_board_industry_name_em=lambda: frame)

    assert akshare_ext.AkshareProvider().get_sector_ranking() == []


def test_get_limit_pool_missing_columns_is_structural_error(monkeypatch):
    frame = pd.DataFrame([{"foo": 1}])
    _install(monkeypatch, stock_zt_pool_em=lambda date=None: frame)

    with pytest.raises(ProviderError) as excinfo:
        akshare_ext.AkshareProvider().get_limit_pool()

    assert excinfo.value.counts_for_breaker is True


def test_get_limit_pool_empty_frame_is_soft(monkeypatch):
    frame = pd.DataFrame(columns=["代码", "名称"])
    _install(monkeypatch, stock_zt_pool_em=lambda date=None: frame)

    assert akshare_ext.AkshareProvider().get_limit_pool() == []
