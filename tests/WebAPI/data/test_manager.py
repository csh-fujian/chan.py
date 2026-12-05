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
    assert health[("empty", "quotes")]["consecutive_failures"] == 1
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
def test_index_quotes_uses_first_non_empty_provider(pg_conn, monkeypatch):
    use_pg(monkeypatch, manager.health_store, pg_conn)
    mgr = manager.DataSourceManager([FailingProvider(), WorkingProvider()])

    rows = mgr.get_index_quotes()

    assert rows == [{"code": "sh000001", "name": "上证指数", "price": 3000.0}]
    health = _by_provider(mgr.health())
    assert health[("alpha", "index_quotes")]["consecutive_failures"] == 1
    assert health[("beta", "index_quotes")]["last_success_at"] is not None


def test_get_manager_singleton_uses_tencent(monkeypatch):
    monkeypatch.setattr(manager, "_MANAGER", None)

    first = manager.get_manager()
    second = manager.get_manager()

    assert first is second
    assert [provider.name for provider in first.providers] == ["tencent"]
