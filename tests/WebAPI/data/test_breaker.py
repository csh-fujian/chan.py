"""熔断契约：连续失败打开、打开期间不调用、冷却后一次探测与恢复。

``breaker_open_until`` 由管理器的 ``time.time()`` 计算（毫秒 epoch），测试用
可拨动的假时钟推进，不做真实等待。
"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.data import health_store, manager
from WebAPI.data.base import ProviderError

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")

BASE = 1_700_000_000.0


class RecordingProvider:
    name = "alpha"

    def __init__(self, ok: bool = False):
        self.calls = 0
        self.ok = ok

    def get_quotes(self, codes):
        self.calls += 1
        if self.ok:
            return {
                "sz.000001": {
                    "code": "sz.000001",
                    "price": 10.0,
                    "provider": self.name,
                }
            }
        raise RuntimeError("boom")


class UnsupportedProvider:
    name = "nope"

    def get_quotes(self, codes):
        raise ProviderError("unsupported")

    def get_index_quotes(self):
        raise ProviderError("unsupported")


class IndexProvider:
    def __init__(self, name: str, rows: list[dict]):
        self.name = name
        self.rows = rows
        self.calls = 0

    def get_index_quotes(self):
        self.calls += 1
        return self.rows


class QuoteProvider:
    def __init__(self, name: str, rows: dict):
        self.name = name
        self.rows = rows
        self.calls = 0

    def get_quotes(self, codes):
        self.calls += 1
        return self.rows


class EmptyProvider:
    name = "empty"

    def __init__(self):
        self.calls = 0

    def get_quotes(self, codes):
        self.calls += 1
        return {}


class InterruptProvider:
    name = "alpha"

    def get_quotes(self, codes):
        raise KeyboardInterrupt("simulated escape")


class ToggleProvider:
    """可切换「空结果」与「传输失败」的提供者。"""

    name = "alpha"

    def __init__(self, mode: str = "empty"):
        self.mode = mode
        self.calls = 0

    def get_quotes(self, codes):
        self.calls += 1
        if self.mode == "empty":
            return {}
        raise RuntimeError("transport boom")


@pytest.fixture(autouse=True)
def _clean_state():
    manager.clear_cache()
    manager._PROBE_INFLIGHT.clear()
    yield
    manager.clear_cache()
    manager._PROBE_INFLIGHT.clear()


def _clock(monkeypatch, start: float = BASE) -> dict:
    now = {"t": start}
    monkeypatch.setattr(manager.time, "time", lambda: now["t"])
    return now


def _configure(monkeypatch, *, failures: int, seconds: float):
    monkeypatch.setattr(manager, "DATA_BREAKER_FAILURES", failures)
    monkeypatch.setattr(manager, "DATA_BREAKER_SECONDS", seconds)
    monkeypatch.setattr(manager, "DATA_QUOTE_CACHE_SECONDS", 0)


def _breaker_ms(row: dict) -> float:
    return row["breaker_open_until"]


def test_breaker_opens_after_threshold_and_skips_provider(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=2, seconds=60)
    _clock(monkeypatch)
    provider = RecordingProvider()
    mgr = manager.DataSourceManager([provider])

    assert mgr.get_quotes(["sz.000001"]) == {}
    assert mgr.get_quotes(["sz.000001"]) == {}

    row = health_store.get_health("alpha", "quotes")
    assert row["consecutive_failures"] == 2
    assert _breaker_ms(row) == pytest.approx((BASE + 60) * 1000, abs=2)

    assert mgr.get_quotes(["sz.000001"]) == {}
    assert provider.calls == 2  # 打开期间不再调用提供者


def test_expired_breaker_allows_probe_and_success_closes(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=1, seconds=30)
    clock = _clock(monkeypatch)
    provider = RecordingProvider(ok=False)
    mgr = manager.DataSourceManager([provider])

    assert mgr.get_quotes(["sz.000001"]) == {}
    assert health_store.get_health("alpha", "quotes")["consecutive_failures"] == 1

    clock["t"] = BASE + 30.0  # 冷却到点：放行一次探测
    provider.ok = True
    out = mgr.get_quotes(["sz.000001"])

    assert out["sz.000001"]["provider"] == "alpha"
    assert provider.calls == 2
    row = health_store.get_health("alpha", "quotes")
    assert row["consecutive_failures"] == 0
    assert row["breaker_open_until"] is None
    assert row["last_error"] is None
    assert row["last_success_at"] is not None


def test_failed_probe_reopens_breaker(pg_conn, monkeypatch):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=1, seconds=30)
    clock = _clock(monkeypatch)
    provider = RecordingProvider(ok=False)
    mgr = manager.DataSourceManager([provider])

    assert mgr.get_quotes(["sz.000001"]) == {}

    clock["t"] = BASE + 30.0  # 探测失败：重新打开
    assert mgr.get_quotes(["sz.000001"]) == {}

    row = health_store.get_health("alpha", "quotes")
    assert provider.calls == 2
    assert row["consecutive_failures"] == 2
    assert _breaker_ms(row) == pytest.approx((BASE + 60) * 1000, abs=2)

    clock["t"] = BASE + 31.0
    assert mgr.get_quotes(["sz.000001"]) == {}
    assert provider.calls == 2  # 重新打开后仍然跳过


def test_only_one_probe_slot_after_expiry(pg_conn, monkeypatch):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=1, seconds=30)
    clock = _clock(monkeypatch, start=BASE)
    provider = RecordingProvider(ok=False)
    mgr = manager.DataSourceManager([provider])

    assert mgr.get_quotes(["sz.000001"]) == {}

    clock["t"] = BASE + 31.0
    assert mgr._is_open("alpha", "quotes") is False  # 拿到唯一探测位
    assert mgr._is_open("alpha", "quotes") is True  # 探测在途，跳过
    manager._PROBE_INFLIGHT.discard(("alpha", "quotes"))
    assert mgr._is_open("alpha", "quotes") is False  # 释放后可再次探测


def test_unsupported_capability_is_not_recorded_as_failure(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=1, seconds=30)
    mgr = manager.DataSourceManager([UnsupportedProvider()])

    assert mgr.get_quotes(["sz.000001"]) == {}
    assert mgr.get_index_quotes() == []
    assert health_store.list_health() == []


def test_index_quotes_order_prefers_akshare(pg_conn, monkeypatch):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=1, seconds=30)
    tencent = IndexProvider("tencent", [])
    akshare = IndexProvider("akshare", [{"code": "000001", "price": 3000.0}])
    mgr = manager.DataSourceManager([tencent, akshare])

    rows = mgr.get_index_quotes()

    assert rows == [{"code": "000001", "price": 3000.0}]
    assert akshare.calls == 1
    assert tencent.calls == 0


def test_quotes_order_prefers_tencent(pg_conn, monkeypatch):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=1, seconds=30)
    akshare = QuoteProvider("akshare", {"sz.000001": {"provider": "akshare"}})
    tencent = QuoteProvider("tencent", {"sz.000001": {"provider": "tencent"}})
    mgr = manager.DataSourceManager([akshare, tencent])

    out = mgr.get_quotes(["sz.000001"])

    assert out["sz.000001"]["provider"] == "tencent"
    assert tencent.calls == 1
    assert akshare.calls == 0


def test_empty_results_are_recorded_without_arming_breaker(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=2, seconds=30)
    provider = EmptyProvider()
    mgr = manager.DataSourceManager([provider])

    for _ in range(3):
        assert mgr.get_quotes(["sz.000001"]) == {}

    row = health_store.get_health("empty", "quotes")
    assert row["consecutive_failures"] == 0  # 软失败不计数
    assert row["last_error"] == "empty result"
    assert row["breaker_open_until"] is None

    # 第四请求仍然触达提供者：没有因「无行情」被熔断跳过。
    assert mgr.get_quotes(["sz.000001"]) == {}
    assert provider.calls == 4


def test_non_breaker_provider_error_does_not_arm_breaker(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=1, seconds=30)

    class NoQuoteProvider:
        name = "noquote"

        def __init__(self):
            self.calls = 0

        def get_quotes(self, codes):
            self.calls += 1
            raise ProviderError("no quote", counts_for_breaker=False)

    provider = NoQuoteProvider()
    mgr = manager.DataSourceManager([provider])

    for _ in range(3):
        assert mgr.get_quotes(["sz.000001"]) == {}

    row = health_store.get_health("noquote", "quotes")
    assert row["consecutive_failures"] == 0  # 软失败不计数
    assert row["breaker_open_until"] is None
    assert provider.calls == 3


def test_empty_results_do_not_contribute_to_breaker_threshold(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=3, seconds=30)
    provider = ToggleProvider(mode="empty")
    mgr = manager.DataSourceManager([provider])

    for _ in range(3):
        assert mgr.get_quotes(["sz.000001"]) == {}
    row = health_store.get_health("alpha", "quotes")
    assert row["consecutive_failures"] == 0
    assert row["breaker_open_until"] is None

    # 三次空结果之后来一次传输失败：只算 1 次，不立即熔断。
    provider.mode = "fail"
    assert mgr.get_quotes(["sz.000001"]) == {}
    row = health_store.get_health("alpha", "quotes")
    assert row["consecutive_failures"] == 1
    assert row["breaker_open_until"] is None

    # 连续三次传输失败才打开熔断。
    assert mgr.get_quotes(["sz.000001"]) == {}
    assert mgr.get_quotes(["sz.000001"]) == {}
    row = health_store.get_health("alpha", "quotes")
    assert row["consecutive_failures"] == 3
    assert row["breaker_open_until"] is not None

    calls_before = provider.calls
    assert mgr.get_quotes(["sz.000001"]) == {}
    assert provider.calls == calls_before  # 打开后跳过


def test_probe_slot_released_when_non_exception_escapes(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, health_store, pg_conn)
    _configure(monkeypatch, failures=1, seconds=30)
    clock = _clock(monkeypatch)
    health_store.record_failure(
        "alpha",
        "quotes",
        "boom",
        0,
        breaker_failures=1,
        breaker_until_ms=int(BASE * 1000),
    )
    clock["t"] = BASE + 1.0  # 冷却已过，允许探测
    mgr = manager.DataSourceManager([InterruptProvider()])

    with pytest.raises(KeyboardInterrupt):
        mgr.get_quotes(["sz.000001"])

    assert ("alpha", "quotes") not in manager._PROBE_INFLIGHT
