"""DataSourceManager 按市场分流：CN 走原回退链，港美只走声明支持该市场的源。

旧行为把整批代码先交给腾讯/新浪；混合请求时它们返回 CN 子集（非空），
管理器误判成功，港美代码丢失。这里锁定修复后的路由契约：

- ``Provider.markets`` 声明提供者能力，默认 ``{"cn"}``；
- CN 分组仍按 ``tencent, sina, akshare`` 回退；
- 港股/美股只交给声明支持该市场的提供者（当前为 AkShare），并使用
  ``quotes:hk`` / ``quotes:us`` 健康记录，避免与 A 股熔断状态混用；
- ``HK_US_QUOTE_ENABLED`` 关闭时跳过港美分组。
"""

from __future__ import annotations

import pytest

from WebAPI import markets
from WebAPI.data import manager
from WebAPI.data.base import Provider
from WebAPI.data.providers import akshare_ext

CURRENCY = {"cn": "CNY", "hk": "HKD", "us": "USD"}


def _quote(code: str, currency: str, provider: str) -> dict:
    return {
        "code": code,
        "name": code,
        "price": 10.0,
        "pre_close": 9.0,
        "open": 9.5,
        "high": 10.5,
        "low": 9.4,
        "volume": 100.0,
        "amount": 1000.0,
        "change_pct": 11.11,
        "currency": currency,
        "provider": provider,
        "as_of": 1,
    }


class FakeTencent:
    name = "tencent"
    markets = {"cn"}

    def __init__(self):
        self.calls: list[list[str]] = []

    def get_quotes(self, codes):
        self.calls.append(list(codes))
        # 真实腾讯只解析 A 股；即使收到港美代码也只会返回 A 股子集。
        return {
            code: _quote(code, "CNY", self.name)
            for code in codes
            if markets.detect_market(code) == "cn"
        }


class FakeSina:
    name = "sina"
    markets = {"cn"}

    def __init__(self):
        self.calls: list[list[str]] = []

    def get_quotes(self, codes):
        self.calls.append(list(codes))
        return {
            code: _quote(code, "CNY", self.name)
            for code in codes
            if markets.detect_market(code) == "cn"
        }


class FakeAkshare:
    name = "akshare"
    markets = {"cn", "hk", "us"}

    def __init__(self):
        self.calls: list[list[str]] = []

    def get_quotes(self, codes):
        self.calls.append(list(codes))
        return {
            code: _quote(
                code, CURRENCY[markets.detect_market(code)], self.name
            )
            for code in codes
        }


class FailingForeign:
    name = "akshare"
    markets = {"cn", "hk", "us"}

    def __init__(self):
        self.calls: list[list[str]] = []

    def get_quotes(self, codes):
        self.calls.append(list(codes))
        market = markets.detect_market(codes[0])
        if market != "cn":
            raise RuntimeError(f"{market} down")
        return {code: _quote(code, "CNY", self.name) for code in codes}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """清缓存并把健康表替换为空实现（无需 PG、不触网）。"""
    manager.clear_cache()
    monkeypatch.setattr(manager.health_store, "get_health", lambda *a, **k: None)
    monkeypatch.setattr(manager.health_store, "record_success", lambda *a, **k: None)
    monkeypatch.setattr(manager.health_store, "record_failure", lambda *a, **k: None)
    yield
    manager.clear_cache()


def test_provider_market_capabilities():
    assert Provider.markets == {"cn"}
    assert FakeTencent.markets == {"cn"}
    assert FakeSina.markets == {"cn"}
    assert akshare_ext.AkshareProvider.markets == {"cn", "hk", "us"}


def test_mixed_market_routes_each_group_to_capable_providers():
    tencent = FakeTencent()
    sina = FakeSina()
    akshare = FakeAkshare()
    mgr = manager.DataSourceManager([tencent, sina, akshare])

    out = mgr.get_quotes(["sz.000001", "hk.00700", "us.MSFT"])

    assert set(out) == {"sz.000001", "hk.00700", "us.MSFT"}
    assert out["sz.000001"]["currency"] == "CNY"
    assert out["hk.00700"]["currency"] == "HKD"
    assert out["us.MSFT"]["currency"] == "USD"

    # 腾讯只拿到 A 股；新浪未被调用；港美分别交给 AkShare。
    assert tencent.calls == [["sz.000001"]]
    assert sina.calls == []
    assert akshare.calls == [["hk.00700"], ["us.MSFT"]]


def test_cn_only_still_uses_original_fallback_chain():
    tencent = FakeTencent()
    sina = FakeSina()
    akshare = FakeAkshare()
    mgr = manager.DataSourceManager([tencent, sina, akshare])

    out = mgr.get_quotes(["sz.000001", "sh.600000"])

    assert set(out) == {"sz.000001", "sh.600000"}
    assert tencent.calls == [["sz.000001", "sh.600000"]]
    assert sina.calls == []
    assert akshare.calls == []


def test_cn_falls_back_to_next_provider_without_foreign_codes():
    """腾讯失败回退新浪时，仍只传 A 股代码。"""

    class BrokenTencent(FakeTencent):
        def get_quotes(self, codes):
            self.calls.append(list(codes))
            raise RuntimeError("tencent down")

    tencent = BrokenTencent()
    sina = FakeSina()
    mgr = manager.DataSourceManager([tencent, sina])

    out = mgr.get_quotes(["sz.000001", "hk.00700"])

    assert set(out) == {"sz.000001"}
    assert tencent.calls == [["sz.000001"]]
    assert sina.calls == [["sz.000001"]]


def test_hk_us_disabled_returns_only_cn(monkeypatch):
    monkeypatch.setattr(akshare_ext, "HK_US_QUOTE_ENABLED", False)
    tencent = FakeTencent()
    akshare = FakeAkshare()
    mgr = manager.DataSourceManager([tencent, akshare])

    out = mgr.get_quotes(["sz.000001", "hk.00700", "us.MSFT"])

    assert set(out) == {"sz.000001"}
    assert tencent.calls == [["sz.000001"]]
    assert akshare.calls == []


def test_foreign_market_failure_does_not_block_cn():
    tencent = FakeTencent()
    foreign = FailingForeign()
    mgr = manager.DataSourceManager([tencent, foreign])

    out = mgr.get_quotes(["sz.000001", "hk.00700", "us.MSFT"])

    assert set(out) == {"sz.000001"}
    # 港美分组各自尝试一次，失败不影响 A 股结果。
    assert foreign.calls == [["hk.00700"], ["us.MSFT"]]


def test_foreign_markets_use_separate_health_api_names(monkeypatch):
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(
        manager.health_store,
        "record_success",
        lambda provider, api_name, latency: recorded.append(
            (provider, api_name)
        ),
    )
    mgr = manager.DataSourceManager(
        [FakeTencent(), FakeSina(), FakeAkshare()]
    )

    mgr.get_quotes(["sz.000001", "hk.00700", "us.MSFT"])

    assert ("tencent", "quotes") in recorded
    assert ("akshare", "quotes:hk") in recorded
    assert ("akshare", "quotes:us") in recorded
    # A 股由腾讯命中，AkShare 不承担 A 股，避免熔断状态混用。
    assert ("akshare", "quotes") not in recorded
