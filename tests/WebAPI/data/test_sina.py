"""新浪行情契约：GBK 解码、字段位置、单位、分块与失败上抛。

样本串按真实 ``hq.sinajs.cn`` 响应构造（逗号分隔，至少 33 个字段）：
名称[0]、今开[1]、昨收[2]、现价[3]、最高[4]、最低[5]、成交量[8]（股）、
成交额[9]（元）。
"""

from __future__ import annotations

import logging

import pytest
import requests

from WebAPI.data.base import ProviderError
from WebAPI.data.providers import sina


def _line(
    symbol: str,
    name: str = "平安银行",
    open_: str = "11.05",
    pre_close: str = "11.00",
    price: str = "11.20",
    high: str = "11.50",
    low: str = "10.90",
    volume: str = "12345678",
    amount: str = "138000000.00",
) -> str:
    fields = ["0"] * 33
    fields[0] = name
    fields[1] = open_
    fields[2] = pre_close
    fields[3] = price
    fields[4] = high
    fields[5] = low
    fields[6] = "11.19"
    fields[7] = "11.20"
    fields[8] = volume
    fields[9] = amount
    fields[30] = "2026-12-06"
    fields[31] = "15:00:00"
    fields[32] = "00"
    return f'var hq_str_{symbol}="{",".join(fields)}";'


class FakeResp:
    def __init__(self, content: bytes, status_code: int = 200):
        self.content = content
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


def _serve(monkeypatch, builder, captured: dict | None = None):
    """按 URL 中的代码列表现造响应；``builder(symbol)`` 返回一行文本。"""

    def fake_get(url, *args, **kwargs):
        if captured is not None:
            captured.setdefault("urls", []).append(url)
            captured["kwargs"] = kwargs
        symbols = url.split("list=", 1)[1].split(",")
        body = "\n".join(builder(symbol) for symbol in symbols)
        return FakeResp(body.encode("gbk"))

    monkeypatch.setattr(sina.requests, "get", fake_get)


def test_parse_two_codes_with_sina_units(monkeypatch):
    captured: dict = {}
    _serve(
        monkeypatch,
        lambda symbol: _line(
            symbol,
            name="平安银行" if symbol == "sz000001" else "浦发银行",
            price="11.20" if symbol == "sz000001" else "8.80",
            pre_close="11.00" if symbol == "sz000001" else "8.70",
        ),
        captured,
    )

    out = sina.SinaProvider().get_quotes(["sz.000001", "sh.600000"])

    assert captured["urls"] == [
        "https://hq.sinajs.cn/list=sz000001,sh600000"
    ]
    assert captured["kwargs"]["headers"]["Referer"] == (
        "https://finance.sina.com.cn"
    )
    assert set(out) == {"sz.000001", "sh.600000"}

    sz = out["sz.000001"]
    assert sz["code"] == "sz.000001"
    assert sz["name"] == "平安银行"
    assert sz["price"] == 11.20
    assert sz["pre_close"] == 11.00
    assert sz["open"] == 11.05
    assert sz["high"] == 11.50
    assert sz["low"] == 10.90
    # 新浪成交量已是股、成交额已是元：不再换算。
    assert sz["volume"] == 12345678.0
    assert sz["amount"] == 138000000.0
    assert sz["change_pct"] == pytest.approx(1.8181, rel=1e-3)
    assert sz["provider"] == "sina"
    assert isinstance(sz["as_of"], int) and sz["as_of"] > 0

    assert out["sh.600000"]["change_pct"] == pytest.approx(1.1494, rel=1e-3)


def test_malformed_or_unknown_codes_are_omitted(monkeypatch):
    _serve(
        monkeypatch,
        lambda symbol: (
            'var hq_str_sz000002="";'
            if symbol == "sz000002"
            else 'var hq_str_sh600000="too,few,fields";'
            if symbol == "sh600000"
            else _line(symbol)
        ),
    )

    out = sina.SinaProvider().get_quotes(
        ["sz.000001", "sh.600000", "sz.000002"]
    )

    assert set(out) == {"sz.000001"}


def test_zero_price_quote_is_omitted(monkeypatch):
    """停牌/未开盘时现价为 0：整条行情丢弃，不参与后续规则判定。"""
    _serve(
        monkeypatch,
        lambda symbol: _line(
            symbol, price="0.000" if symbol == "sz000001" else "11.20"
        ),
    )

    out = sina.SinaProvider().get_quotes(["sz.000001", "sh.600000"])

    assert set(out) == {"sh.600000"}


def test_bare_codes_get_market_prefix(monkeypatch):
    captured: dict = {}
    _serve(monkeypatch, lambda symbol: _line(symbol), captured)

    out = sina.SinaProvider().get_quotes(["000001", "600000"])

    assert captured["urls"] == [
        "https://hq.sinajs.cn/list=sz000001,sh600000"
    ]
    assert set(out) == {"000001", "600000"}


def test_empty_codes_returns_empty_without_request(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("空代码列表不应发起请求")

    monkeypatch.setattr(sina.requests, "get", fail)

    assert sina.SinaProvider().get_quotes([]) == {}


def test_network_error_raises_provider_error(monkeypatch):
    def boom(*args, **kwargs):
        raise requests.RequestException("network down")

    monkeypatch.setattr(sina.requests, "get", boom)

    with pytest.raises(ProviderError):
        sina.SinaProvider().get_quotes(["sz.000001"])


def test_unparseable_body_raises_provider_error(monkeypatch):
    _serve(monkeypatch, lambda symbol: 'var hq_str_sz000001="only,two";')

    with pytest.raises(ProviderError) as excinfo:
        sina.SinaProvider().get_quotes(["sz.000001"])

    assert excinfo.value.counts_for_breaker is False


def test_garbage_body_counts_for_breaker(monkeypatch):
    # 零 var hq_str_* 行（HTML/反爬/截断）属于结构错误，参与熔断。
    _serve(monkeypatch, lambda symbol: "<html><body>blocked</body></html>")

    with pytest.raises(ProviderError) as excinfo:
        sina.SinaProvider().get_quotes(["sz.000001"])

    assert excinfo.value.counts_for_breaker is True


def test_120_codes_split_into_two_requests_and_merged(monkeypatch):
    codes = [f"sz.{index:06d}" for index in range(1, 121)]
    captured: dict = {}
    _serve(monkeypatch, lambda symbol: _line(symbol), captured)

    out = sina.SinaProvider().get_quotes(codes)

    urls = captured["urls"]
    assert len(urls) == 2
    first = urls[0].split("list=", 1)[1].split(",")
    second = urls[1].split("list=", 1)[1].split(",")
    assert len(first) == 60
    assert len(second) == 60
    assert first[0] == "sz000001"
    assert second[-1] == "sz000120"
    assert len(out) == 120
    assert out["sz.000120"]["volume"] == 12345678.0


def test_more_than_200_codes_is_truncated_with_warning(monkeypatch, caplog):
    codes = [f"sz.{index:06d}" for index in range(1, 206)]
    captured: dict = {}
    _serve(monkeypatch, lambda symbol: _line(symbol), captured)
    caplog.set_level(logging.WARNING, logger="data.sina")

    out = sina.SinaProvider().get_quotes(codes)

    requested = [
        symbol
        for url in captured["urls"]
        for symbol in url.split("list=", 1)[1].split(",")
    ]
    assert len(requested) == 200
    assert len(out) == 200
    assert "sz000205" not in requested
    assert any("截断" in record.message for record in caplog.records)


def test_index_quotes_is_unsupported():
    with pytest.raises(ProviderError, match="unsupported"):
        sina.SinaProvider().get_index_quotes()
