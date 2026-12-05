"""实时行情适配契约：代码映射、float 化与失败降级（monkeypatch akshare）。"""

from __future__ import annotations

import sys
import types

import pandas as pd

from WebAPI.alerts import quotes


def _fake_akshare(df=None, exc=None):
    module = types.ModuleType("akshare")

    def stock_zh_a_spot_em():
        if exc is not None:
            raise exc
        return df

    module.stock_zh_a_spot_em = stock_zh_a_spot_em
    return module


def _spot_df():
    return pd.DataFrame(
        [
            {
                "代码": "000001",
                "最新价": 12.5,
                "昨收": 12.0,
                "今开": 12.1,
                "最高": 12.7,
                "最低": 11.9,
                "成交量": 123400,
            },
            {
                "代码": "600000",
                "最新价": "8.80",
                "昨收": 8.7,
                "今开": 8.75,
                "最高": 8.9,
                "最低": 8.6,
                "成交量": "555",
            },
        ]
    )


def test_normalize_strips_exchange_prefix():
    assert quotes.normalize("sz.000001") == "000001"
    assert quotes.normalize("sh.600000") == "600000"
    assert quotes.normalize("000001") == "000001"
    assert quotes.normalize("") == ""


def test_fetch_quotes_maps_original_codes(monkeypatch):
    monkeypatch.setitem(sys.modules, "akshare", _fake_akshare(df=_spot_df()))

    out = quotes.fetch_quotes(["sz.000001", "sh.600000", "sz.000002"])

    assert set(out) == {"sz.000001", "sh.600000"}
    assert out["sz.000001"]["code"] == "sz.000001"
    assert isinstance(out["sz.000001"]["price"], float)
    assert out["sz.000001"]["price"] == 12.5
    assert out["sz.000001"]["pre_close"] == 12.0
    assert out["sz.000001"]["volume"] == 123400.0
    assert out["sh.600000"]["price"] == 8.8


def test_fetch_quotes_returns_empty_on_error(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "akshare",
        _fake_akshare(exc=RuntimeError("network down")),
    )

    assert quotes.fetch_quotes(["sz.000001"]) == {}


def test_fetch_quotes_without_codes_does_not_call_akshare(monkeypatch):
    def _boom():
        raise AssertionError("should not be called")

    module = types.ModuleType("akshare")
    module.stock_zh_a_spot_em = _boom
    monkeypatch.setitem(sys.modules, "akshare", module)

    assert quotes.fetch_quotes([]) == {}
