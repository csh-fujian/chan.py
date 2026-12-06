"""市场识别与代码归一：``detect_market`` / ``normalize_code`` / ``provider_code``。

港股代码（5 位数字、``hk.`` 前缀、``.HK`` 后缀）、美股代码（纯字母、
``us.`` 前缀、点号分隔）与 A 股代码（``sh./sz./bj.`` 前缀、``.SH/.SZ/.BJ``
后缀）都要能识别；无法识别时 A 股兜底。
"""

from __future__ import annotations

import pytest

from WebAPI import markets


def test_markets_constant():
    assert markets.MARKETS == ("cn", "hk", "us")


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # A 股：前缀/后缀/裸代码
        ("sz.000001", "cn"),
        ("sh.600000", "cn"),
        ("bj.430047", "cn"),
        ("sz000001", "cn"),
        ("000001", "cn"),
        ("600000", "cn"),
        ("000001.SZ", "cn"),
        ("600000.SH", "cn"),
        ("430047.BJ", "cn"),
        # 港股：5 位数字、hk. 前缀、.HK 后缀
        ("00700", "hk"),
        ("hk.00700", "hk"),
        ("hk00700", "hk"),
        ("00700.HK", "hk"),
        # 美股：纯字母、us. 前缀、点号分隔
        ("AAPL", "us"),
        ("aapl", "us"),
        ("us.AAPL", "us"),
        ("MSFT", "us"),
        ("BRK.B", "us"),
        ("AAPL.US", "us"),
        # 兜底
        ("", "cn"),
        ("???", "cn"),
        ("000001.XX", "cn"),
    ],
)
def test_detect_market(code, expected):
    assert markets.detect_market(code) == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # A 股
        ("000001", "sz.000001"),
        ("sz.000001", "sz.000001"),
        ("sz000001", "sz.000001"),
        ("000001.SZ", "sz.000001"),
        ("000001.sz", "sz.000001"),
        ("sh.600000", "sh.600000"),
        ("600000", "sh.600000"),
        ("600000.SH", "sh.600000"),
        ("688981", "sh.688981"),
        ("300750", "sz.300750"),
        ("bj.430047", "bj.430047"),
        ("430047.BJ", "bj.430047"),
        # 港股
        ("00700", "hk.00700"),
        ("hk.00700", "hk.00700"),
        ("hk00700", "hk.00700"),
        ("00700.HK", "hk.00700"),
        # 美股
        ("AAPL", "us.AAPL"),
        ("aapl", "us.AAPL"),
        ("us.AAPL", "us.AAPL"),
        ("us.aapl", "us.AAPL"),
        ("BRK.B", "us.BRK.B"),
        ("AAPL.US", "us.AAPL"),
        # 非法
        ("", ""),
        ("   ", ""),
        ("!!!", ""),
        ("000001.XX", ""),
    ],
)
def test_normalize_code_without_market(code, expected):
    assert markets.normalize_code(code) == expected


@pytest.mark.parametrize(
    ("code", "market", "expected"),
    [
        ("00700", "hk", "hk.00700"),
        ("000001", "cn", "sz.000001"),
        ("600000", "cn", "sh.600000"),
        ("AAPL", "us", "us.AAPL"),
        ("AAPL", "cn", ""),
        ("00700", "cn", ""),
        ("000001", "hk", ""),
        ("000001", "us", ""),
        ("", "cn", ""),
        ("AAPL", "bogus", ""),
    ],
)
def test_normalize_code_with_explicit_market(code, market, expected):
    assert markets.normalize_code(code, market) == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("sz.000001", "000001"),
        ("000001", "000001"),
        ("sh.600000", "600000"),
        ("hk.00700", "00700"),
        ("00700", "00700"),
        ("00700.HK", "00700"),
        ("us.MSFT", "MSFT"),
        ("msft", "MSFT"),
        ("us.BRK.B", "BRK.B"),
        ("", ""),
        ("!!!", ""),
    ],
)
def test_provider_code(code, expected):
    assert markets.provider_code(code) == expected


@pytest.mark.parametrize(
    ("market", "expected"),
    [("cn", "CNY"), ("hk", "HKD"), ("us", "USD"), ("", ""), ("bogus", "")],
)
def test_currency(market, expected):
    assert markets.currency(market) == expected
