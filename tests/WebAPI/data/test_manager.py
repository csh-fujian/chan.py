"""DataSourceManager 契约：多源回退、健康记录、缓存与永不抛异常。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.data import manager

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")


def _quote(code: str) -> dict:
    return {
        "code": code,
        "name": "测试",
        "price": 10.0,
        "pre_close": 9.0,
        "open": 9.5,
        "high": 10.5,
        "low": 9.4,
        "volume": 100.0,
        "amount": 1000.0,
        "change_pct": 11.11,
        "provider": "beta",
        "as_of": 1,
    }


class FailingProvider:
    name = "alpha"

    def get_quotes(self, codes):
        raise RuntimeError("alpha boom")

    def get_index_quotes(self):
        raise RuntimeError("alpha index boom")


class WorkingProvider:
    name = "beta"

    def __init__(self, rows: dict | None = None):
        self.calls = 0
        self.rows = rows if rows is not None else {"sz.000001": _quote("sz.000001")}

    def get_quotes(self, codes):
        self.calls += 1
        return self.rows

    def get_index_quotes(self):
        return [{"code": "sh000001", "name": "上证指数", "price": 3000.0}]


def _by_provider(health: list[dict]) -> dict:
    return {(row["provider"], row["api_name"]): row for row in health}


@pytest.fixture(autouse=True)
def _clean_cache():
    manager.clear_cache()
    yield
    manager.clear_cache()


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_fallback_and_health_records(pg_conn, monkeypatch):
    use_pg(monkeypatch, manager.health_store, pg_conn)
    mgr = manager.DataSourceManager([FailingProvider(), WorkingProvider()])

    out = mgr.get_quotes(["sz.000001"])

    assert out == {"sz.000001": _quote("sz.000001")}
    health = _by_provider(mgr.health())
    assert health[("alpha", "quotes")]["consecutive_failures"] == 1
    assert "alpha boom" in health[("alpha", "quotes")]["last_error"]
    assert health[("beta", "quotes")]["last_success_at"] is not None
    assert health[("beta", "quotes")]["consecutive_failures"] == 0


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_all_providers_fail_returns_empty_without_raising(pg_conn, monkeypatch):
    use_pg(monkeypatch, manager.health_store, pg_conn)
    mgr = manager.DataSourceManager([FailingProvider(), FailingProvider()])

    assert mgr.get_quotes(["sz.000001"]) == {}

    health = _by_provider(mgr.health())
    assert health[("alpha", "quotes")]["consecutive_failures"] == 2


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_empty_result_falls_back_and_is_recorded(pg_conn, monkeypatch):
    use_pg(monkeypatch, manager.health_store, pg_conn)
    empty = WorkingProvider(rows={})
    empty.name = "empty"
    mgr = manager.DataSourceManager([empty, WorkingProvider()])

    out = mgr.get_quotes(["sz.000001"])

    assert out == {"sz.000001": _quote("sz.000001")}
    health = _by_provider(mgr.health())
    # 空结果属于软失败：记录错误但不计入熔断计数。
    assert health[("empty", "quotes")]["consecutive_failures"] == 0
    assert health[("empty", "quotes")]["last_error"] == "empty result"


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_cache_is_order_independent_and_skips_providers_and_health(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, manager.health_store, pg_conn)
    monkeypatch.setattr(manager, "DATA_QUOTE_CACHE_SECONDS", 60)
    provider = WorkingProvider()
    mgr = manager.DataSourceManager([provider])

    mgr.get_quotes(["sz.000001", "sh.600000"])
    assert provider.calls == 1

    def fail(*args, **kwargs):
        pytest.fail("缓存命中不应触达提供者或健康表")

    monkeypatch.setattr(provider, "get_quotes", fail)
    monkeypatch.setattr(manager.health_store, "record_success", fail)
    monkeypatch.setattr(manager.health_store, "record_failure", fail)

    again = mgr.get_quotes(["sh.600000", "sz.000001"])

    assert again == {"sz.000001": _quote("sz.000001")}


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_cache_expires_after_ttl(pg_conn, monkeypatch):
    use_pg(monkeypatch, manager.health_store, pg_conn)
    monkeypatch.setattr(manager, "DATA_QUOTE_CACHE_SECONDS", 0.5)

    clock = {"now": 1000.0}
    monkeypatch.setattr(manager.time, "monotonic", lambda: clock["now"])
    calls: list[list[str]] = []

    class ChangingProvider:
        name = "beta"

        def get_quotes(self, codes):
            calls.append(list(codes))
            quote = _quote("sz.000001")
            quote["price"] = 10.0 + len(calls)
            return {"sz.000001": quote}

        def get_index_quotes(self):
            return []

    mgr = manager.DataSourceManager([ChangingProvider()])
    codes = ["sz.000001"]

    first = mgr.get_quotes(codes)
    clock["now"] = 1000.4  # 仍在 0.5s TTL 内
    cached = mgr.get_quotes(codes)
    clock["now"] = 1000.6  # 已过期
    fresh = mgr.get_quotes(codes)

    assert first == cached
    assert len(calls) == 2
    assert cached["sz.000001"]["price"] == 11.0
    assert fresh["sz.000001"]["price"] == 12.0


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_index_quotes_uses_first_non_empty_provider(pg_conn, monkeypatch):
    use_pg(monkeypatch, manager.health_store, pg_conn)
    mgr = manager.DataSourceManager([FailingProvider(), WorkingProvider()])

    rows = mgr.get_index_quotes()

    assert rows == [{"code": "sh000001", "name": "上证指数", "price": 3000.0}]
    health = _by_provider(mgr.health())
    assert health[("alpha", "index_quotes")]["consecutive_failures"] == 1
    assert health[("beta", "index_quotes")]["last_success_at"] is not None


def test_get_manager_singleton_uses_default_provider_order(monkeypatch):
    monkeypatch.setattr(manager, "_MANAGER", None)

    first = manager.get_manager()
    second = manager.get_manager()

    assert first is second
    assert [provider.name for provider in first.providers] == [
        "mairui",
        "tencent",
        "sina",
        "akshare",
    ]


def test_get_quotes_chunks_more_than_max_codes(monkeypatch):
    """超过 200 个代码时按 200 分块走提供者，结果合并（告警引擎可传全量）。"""
    monkeypatch.setattr(manager.health_store, "get_health", lambda *a, **k: None)
    monkeypatch.setattr(manager.health_store, "record_success", lambda *a, **k: None)
    monkeypatch.setattr(manager.health_store, "record_failure", lambda *a, **k: None)
    calls: list[list[str]] = []

    class EchoProvider:
        name = "beta"

        def get_quotes(self, codes):
            calls.append(list(codes))
            return {code: _quote(code) for code in codes}

    mgr = manager.DataSourceManager([EchoProvider()])
    codes = [f"sz.{index:06d}" for index in range(1, 451)]

    out = mgr.get_quotes(codes)

    assert [len(call) for call in calls] == [200, 200, 50]
    assert len(out) == 450
    assert set(out) == set(codes)
