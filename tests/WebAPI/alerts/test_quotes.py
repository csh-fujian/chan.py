"""实时行情适配契约：保留签名，内部委托 ``DataSourceManager``。

``fetch_quotes`` 不再直接调用 akshare；任何异常都退化为 ``{}``，行情源选择、
熔断与缓存全部交给 ``WebAPI.data``。
"""

from __future__ import annotations

from WebAPI.alerts import quotes


def test_normalize_strips_exchange_prefix():
    assert quotes.normalize("sz.000001") == "000001"
    assert quotes.normalize("sh.600000") == "600000"
    assert quotes.normalize("000001") == "000001"
    assert quotes.normalize("") == ""


def test_fetch_quotes_delegates_to_manager(monkeypatch):
    calls: list[list[str]] = []

    class FakeManager:
        def get_quotes(self, codes):
            calls.append(list(codes))
            return {"sz.000001": {"code": "sz.000001", "price": 12.5}}

    monkeypatch.setattr(quotes, "get_manager", lambda: FakeManager())

    out = quotes.fetch_quotes(["sz.000001", "sh.600000"])

    assert out == {"sz.000001": {"code": "sz.000001", "price": 12.5}}
    assert calls == [["sz.000001", "sh.600000"]]


def test_fetch_quotes_returns_empty_on_error(monkeypatch):
    class FakeManager:
        def get_quotes(self, codes):
            raise RuntimeError("manager down")

    monkeypatch.setattr(quotes, "get_manager", lambda: FakeManager())

    assert quotes.fetch_quotes(["sz.000001"]) == {}


def test_fetch_quotes_without_codes_does_not_call_manager(monkeypatch):
    class FakeManager:
        def get_quotes(self, codes):
            raise AssertionError("should not be called")

    monkeypatch.setattr(quotes, "get_manager", lambda: FakeManager())

    assert quotes.fetch_quotes([]) == {}
