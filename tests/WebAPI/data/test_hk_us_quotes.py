"""AkShare 港股/美股报价：列名映射、币种、开关与按市场隔离。

所有用例 monkeypatch ``akshare`` 返回固定 DataFrame，不触网、不依赖 akshare
是否安装。A 股路径与既有契约保持一致（成交量「手」→「股」、现价≤0 丢弃）。
"""

from __future__ import annotations

import sys
import types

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


def _cn_frame() -> pd.DataFrame:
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
                "成交量": 1234,
                "成交额": 1_500_000.0,
                "涨跌幅": 4.16,
            }
        ]
    )


def _hk_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "代码": "00700",
                "名称": "腾讯控股",
                "最新价": 380.0,
                "昨收": 375.0,
                "今开": 376.0,
                "最高": 385.0,
                "最低": 374.0,
                "成交量": 12_345_678,
                "成交额": 4.7e9,
                "涨跌幅": 1.33,
            }
        ]
    )


def _us_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "代码": "105.MSFT",
                "名称": "微软",
                "最新价": 420.0,
                "昨收价": 415.0,
                "开盘价": 416.0,
                "最高价": 422.0,
                "最低价": 414.0,
                "成交量": 2_345_678,
                "成交额": 9.8e8,
                "涨跌幅": 1.2,
            }
        ]
    )


def test_mixed_market_quotes(monkeypatch):
    """一次调用混合市场：A 股走原路径，港美列名与币种各自映射。"""
    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _cn_frame(),
        stock_hk_spot_em=lambda: _hk_frame(),
        stock_us_spot_em=lambda: _us_frame(),
    )

    out = akshare_ext.AkshareProvider().get_quotes(
        ["sz.000001", "hk.00700", "us.MSFT"]
    )

    assert set(out) == {"sz.000001", "hk.00700", "us.MSFT"}

    # A 股：行为不变（成交量手→股、币种 CNY）。
    cn = out["sz.000001"]
    assert cn["currency"] == "CNY"
    assert cn["name"] == "平安银行"
    assert cn["price"] == 12.5
    assert cn["volume"] == 123_400.0
    assert cn["amount"] == 1_500_000.0
    assert cn["change_pct"] == 4.16
    assert cn["code"] == "sz.000001"
    assert cn["provider"] == "akshare"
    assert isinstance(cn["as_of"], int) and cn["as_of"] > 0

    # 港股：成交量已是股（不再 ×100），币种 HKD。
    hk = out["hk.00700"]
    assert hk["currency"] == "HKD"
    assert hk["name"] == "腾讯控股"
    assert hk["price"] == 380.0
    assert hk["pre_close"] == 375.0
    assert hk["open"] == 376.0
    assert hk["high"] == 385.0
    assert hk["low"] == 374.0
    assert hk["volume"] == 12_345_678.0
    assert hk["amount"] == 4.7e9
    assert hk["change_pct"] == 1.33
    assert hk["code"] == "hk.00700"
    assert hk["provider"] == "akshare"
    assert isinstance(hk["as_of"], int) and hk["as_of"] > 0

    # 美股：代码取最后一个点后的简称，开盘/昨收列名与港股不同。
    us = out["us.MSFT"]
    assert us["currency"] == "USD"
    assert us["name"] == "微软"
    assert us["price"] == 420.0
    assert us["pre_close"] == 415.0
    assert us["open"] == 416.0
    assert us["high"] == 422.0
    assert us["low"] == 414.0
    assert us["volume"] == 2_345_678.0
    assert us["amount"] == 9.8e8
    assert us["change_pct"] == 1.2
    assert us["code"] == "us.MSFT"
    assert us["provider"] == "akshare"


def test_hk_us_disabled_returns_cn_only(monkeypatch):
    """开关关闭时港美分组直接返回空，且不调用港美接口。"""

    def boom_hk():
        pytest.fail("关闭时不应调用港股接口")

    def boom_us():
        pytest.fail("关闭时不应调用美股接口")

    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _cn_frame(),
        stock_hk_spot_em=boom_hk,
        stock_us_spot_em=boom_us,
    )
    monkeypatch.setattr(akshare_ext, "HK_US_QUOTE_ENABLED", False)

    out = akshare_ext.AkshareProvider().get_quotes(
        ["sz.000001", "hk.00700", "us.MSFT"]
    )

    assert set(out) == {"sz.000001"}


def test_hk_us_disabled_only_foreign_returns_empty(monkeypatch):
    def boom():
        pytest.fail("关闭时不应调用港美接口")

    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _cn_frame(),
        stock_hk_spot_em=boom,
        stock_us_spot_em=boom,
    )
    monkeypatch.setattr(akshare_ext, "HK_US_QUOTE_ENABLED", False)

    assert akshare_ext.AkshareProvider().get_quotes(
        ["hk.00700", "us.MSFT"]
    ) == {}


def test_hk_source_failure_does_not_affect_cn_and_us(monkeypatch):
    def boom_hk():
        raise RuntimeError("hk down")

    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _cn_frame(),
        stock_hk_spot_em=boom_hk,
        stock_us_spot_em=lambda: _us_frame(),
    )

    out = akshare_ext.AkshareProvider().get_quotes(
        ["sz.000001", "hk.00700", "us.MSFT"]
    )

    assert set(out) == {"sz.000001", "us.MSFT"}


def test_hk_us_source_failure_returns_cn_only(monkeypatch):
    def boom():
        raise RuntimeError("foreign down")

    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _cn_frame(),
        stock_hk_spot_em=boom,
        stock_us_spot_em=boom,
    )

    out = akshare_ext.AkshareProvider().get_quotes(
        ["sz.000001", "hk.00700", "us.MSFT"]
    )

    assert set(out) == {"sz.000001"}


def test_foreign_only_source_failure_returns_empty_without_raising(monkeypatch):
    def boom():
        raise RuntimeError("foreign down")

    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _cn_frame(),
        stock_hk_spot_em=boom,
        stock_us_spot_em=boom,
    )

    assert akshare_ext.AkshareProvider().get_quotes(
        ["hk.00700", "us.MSFT"]
    ) == {}


def test_cn_source_failure_keeps_foreign_quotes(monkeypatch):
    def boom_cn():
        raise RuntimeError("cn down")

    _install(
        monkeypatch,
        stock_zh_a_spot_em=boom_cn,
        stock_hk_spot_em=lambda: _hk_frame(),
        stock_us_spot_em=lambda: _us_frame(),
    )

    out = akshare_ext.AkshareProvider().get_quotes(
        ["sz.000001", "hk.00700", "us.MSFT"]
    )

    assert set(out) == {"hk.00700", "us.MSFT"}


def test_cn_only_failure_still_raises(monkeypatch):
    """A 股行为保持不变：只请求 A 股时源失败仍上抛 ProviderError。"""

    def boom_cn():
        raise RuntimeError("cn down")

    _install(monkeypatch, stock_zh_a_spot_em=boom_cn)

    with pytest.raises(ProviderError):
        akshare_ext.AkshareProvider().get_quotes(["sz.000001"])


def test_unknown_foreign_codes_are_skipped(monkeypatch):
    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _cn_frame(),
        stock_hk_spot_em=lambda: _hk_frame(),
        stock_us_spot_em=lambda: _us_frame(),
    )

    out = akshare_ext.AkshareProvider().get_quotes(
        ["hk.09988", "us.NOPE", "zzzz"]
    )

    assert out == {}


def test_zero_price_is_omitted_for_all_markets(monkeypatch):
    hk = _hk_frame()
    hk.loc[0, "最新价"] = 0.0
    us = _us_frame()
    us.loc[0, "最新价"] = 0.0
    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _cn_frame(),
        stock_hk_spot_em=lambda: hk,
        stock_us_spot_em=lambda: us,
    )

    out = akshare_ext.AkshareProvider().get_quotes(
        ["sz.000001", "hk.00700", "us.MSFT"]
    )

    assert set(out) == {"sz.000001"}


def test_hk_us_missing_columns_are_isolated(monkeypatch):
    """港美源结构错误同样只影响该市场。"""
    _install(
        monkeypatch,
        stock_zh_a_spot_em=lambda: _cn_frame(),
        stock_hk_spot_em=lambda: pd.DataFrame([{"foo": 1}]),
        stock_us_spot_em=lambda: pd.DataFrame([{"bar": 2}]),
    )

    out = akshare_ext.AkshareProvider().get_quotes(
        ["sz.000001", "hk.00700", "us.MSFT"]
    )

    assert set(out) == {"sz.000001"}
