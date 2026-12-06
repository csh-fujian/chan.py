"""腾讯行情提供者契约：GBK 解码、字段位置、代码映射与失败上抛。

样本串按真实 ``qt.gtimg.cn`` 响应构造（``~`` 分隔，至少 38 个字段）：
名称[1]、现价[3]、昨收[4]、今开[5]、成交量[6]、最高[33]、最低[34]、成交额[37]。
"""

from __future__ import annotations

import pytest
import requests

from WebAPI.data.base import ProviderError
from WebAPI.data.providers import tencent

SZ_LINE = (
    'v_sz000001="51~平安银行~000001~11.20~11.00~11.05~123456~60000~63456~'
    "11.19~1000~11.18~2000~11.17~3000~11.16~4000~11.15~5000~11.21~1100~"
    "11.22~2200~11.23~3300~11.24~4400~11.25~5500~~20261206150000~0.20~1.82~"
    '11.50~10.90~11.20/123456/138000000~123456~13800~0.64~5.20";'
)

SH_LINE = (
    'v_sh600000="51~浦发银行~600000~8.80~8.70~8.75~654321~30000~354321~'
    "8.79~1000~8.78~2000~8.77~3000~8.76~4000~8.75~5000~8.81~1100~"
    "8.82~2200~8.83~3300~8.84~4400~8.85~5500~~20261206150000~0.10~1.15~"
    '8.90~8.60~8.80/654321/57580000~654321~5758~0.58~6.10";'
)


class FakeResp:
    def __init__(self, content: bytes, status_code: int = 200):
        self.content = content
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


def _serve(monkeypatch, body: str, captured: dict | None = None):
    def fake_get(url, *args, **kwargs):
        if captured is not None:
            captured["url"] = url
            captured["kwargs"] = kwargs
        return FakeResp(body.encode("gbk"))

    monkeypatch.setattr(tencent.requests, "get", fake_get)


def test_sample_lines_have_real_field_positions():
    assert len(SZ_LINE.split('="', 1)[1].rstrip('";').split("~")) >= 38

    fields = SZ_LINE.split('="', 1)[1].rstrip('";').split("~")
    assert fields[1] == "平安银行"
    assert fields[3] == "11.20"
    assert fields[33] == "11.50"
    assert fields[34] == "10.90"
    assert fields[37] == "13800"


def test_parse_two_codes(monkeypatch):
    captured: dict = {}
    _serve(monkeypatch, f"{SZ_LINE}\n{SH_LINE}\n", captured)

    out = tencent.TencentProvider().get_quotes(["sz.000001", "sh.600000"])

    assert captured["url"] == "https://qt.gtimg.cn/q=sz000001,sh600000"
    assert set(out) == {"sz.000001", "sh.600000"}

    sz = out["sz.000001"]
    assert sz["code"] == "sz.000001"
    assert sz["name"] == "平安银行"
    assert sz["price"] == 11.20
    assert sz["pre_close"] == 11.00
    assert sz["open"] == 11.05
    # 腾讯原始单位为「手」与「万元」：统一换算为「股」与「元」。
    assert sz["volume"] == 12_345_600.0
    assert sz["high"] == 11.50
    assert sz["low"] == 10.90
    assert sz["amount"] == 138_000_000.0
    assert sz["change_pct"] == pytest.approx(1.8181, rel=1e-3)
    assert sz["provider"] == "tencent"
    assert isinstance(sz["as_of"], int) and sz["as_of"] > 0

    assert out["sh.600000"]["name"] == "浦发银行"
    assert out["sh.600000"]["change_pct"] == pytest.approx(1.1494, rel=1e-3)


def test_malformed_or_unknown_codes_are_omitted(monkeypatch):
    _serve(monkeypatch, f'{SZ_LINE}\nv_sh600000="too~short";\n')

    out = tencent.TencentProvider().get_quotes(
        ["sz.000001", "sh.600000", "sz.000002"]
    )

    assert set(out) == {"sz.000001"}


def test_zero_price_quote_is_omitted(monkeypatch):
    """停牌/未开盘时现价为 0：整条行情丢弃，不参与后续规则判定。"""
    fields = SZ_LINE.split('="', 1)[1].rstrip('";').split("~")
    fields[3] = "0.000"
    zero_line = 'v_sz000001="' + "~".join(fields) + '";'
    _serve(monkeypatch, f"{zero_line}\n{SH_LINE}\n")

    out = tencent.TencentProvider().get_quotes(["sz.000001", "sh.600000"])

    assert set(out) == {"sh.600000"}


def test_bare_codes_get_market_prefix(monkeypatch):
    captured: dict = {}
    _serve(monkeypatch, f"{SZ_LINE}\n{SH_LINE}\n", captured)

    out = tencent.TencentProvider().get_quotes(["000001", "600000"])

    assert captured["url"] == "https://qt.gtimg.cn/q=sz000001,sh600000"
    assert set(out) == {"000001", "600000"}


def test_empty_codes_returns_empty_without_request(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("空代码列表不应发起请求")

    monkeypatch.setattr(tencent.requests, "get", fail)

    assert tencent.TencentProvider().get_quotes([]) == {}


def test_network_error_raises_provider_error(monkeypatch):
    def boom(*args, **kwargs):
        raise requests.RequestException("network down")

    monkeypatch.setattr(tencent.requests, "get", boom)

    with pytest.raises(ProviderError):
        tencent.TencentProvider().get_quotes(["sz.000001"])


def test_unparseable_body_raises_provider_error(monkeypatch):
    _serve(monkeypatch, 'v_sz000001="only~two";')

    with pytest.raises(ProviderError) as excinfo:
        tencent.TencentProvider().get_quotes(["sz.000001"])

    # 结构完整但没有有效行情：记录失败但不算熔断失败。
    assert excinfo.value.counts_for_breaker is False


def test_garbage_body_counts_for_breaker(monkeypatch):
    # 零 v_* 行（HTML/反爬/截断）属于结构错误，参与熔断。
    _serve(monkeypatch, "<html><body>blocked</body></html>")

    with pytest.raises(ProviderError) as excinfo:
        tencent.TencentProvider().get_quotes(["sz.000001"])

    assert excinfo.value.counts_for_breaker is True


def test_empty_numeric_fields_are_none_not_zero(monkeypatch):
    fields = SZ_LINE.split('="', 1)[1].rstrip('";').split("~")
    assert len(fields) == 40
    for index in (5, 6, 33, 34, 37):  # 今开 / 成交量 / 最高 / 最低 / 成交额
        fields[index] = ""

    _serve(monkeypatch, 'v_sz000001="' + "~".join(fields) + '";')
    quote = tencent.TencentProvider().get_quotes(["sz.000001"])["sz.000001"]

    assert quote["name"] == "平安银行"
    assert quote["price"] == 11.20
    assert quote["pre_close"] == 11.00
    assert quote["open"] is None
    assert quote["volume"] is None
    assert quote["high"] is None
    assert quote["low"] is None
    assert quote["amount"] is None


def test_index_quotes_is_unsupported():
    with pytest.raises(ProviderError, match="unsupported"):
        tencent.TencentProvider().get_index_quotes()


def test_sector_and_limit_pool_are_unsupported():
    provider = tencent.TencentProvider()

    with pytest.raises(ProviderError, match="unsupported"):
        provider.get_sector_ranking()
    with pytest.raises(ProviderError, match="unsupported"):
        provider.get_limit_pool()


def _generic_line(symbol: str) -> str:
    fields = ["0"] * 40
    fields[1] = f"股票{symbol}"
    fields[3] = "10.00"
    fields[4] = "9.90"
    fields[5] = "9.95"
    fields[6] = "100"
    fields[33] = "10.50"
    fields[34] = "9.50"
    fields[37] = "123.45"
    return f'v_{symbol}="{"~".join(fields)}";'


def test_120_codes_split_into_two_requests_and_merged(monkeypatch):
    codes = [f"sz.{index:06d}" for index in range(1, 121)]
    urls: list[str] = []

    def fake_get(url, *args, **kwargs):
        urls.append(url)
        symbols = url.split("q=", 1)[1].split(",")
        body = "\n".join(_generic_line(symbol) for symbol in symbols)
        return FakeResp(body.encode("gbk"))

    monkeypatch.setattr(tencent.requests, "get", fake_get)

    out = tencent.TencentProvider().get_quotes(codes)

    assert len(urls) == 2
    first = urls[0].split("q=", 1)[1].split(",")
    second = urls[1].split("q=", 1)[1].split(",")
    assert first[0] == "sz000001" and len(first) == 60
    assert second[-1] == "sz000120" and len(second) == 60
    assert len(out) == 120
    assert out["sz.000120"]["volume"] == 10_000.0
    assert out["sz.000120"]["amount"] == 1_234_500.0
