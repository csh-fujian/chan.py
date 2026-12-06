"""市场广度：管理器回退/缓存/健康，以及 AkShare 快照解析（不触网）。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.data import manager
from WebAPI.data.base import ProviderError
from WebAPI.data.providers import akshare_ext

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

_SAMPLE = {
    "up": 10,
    "down": 2,
    "flat": 0,
    "limit_up": 1,
    "limit_down": 0,
    "total": 12,
    "up_ratio": 0.8333,
    "median_change_pct": 0.5,
    "total_amount": 123.0,
}


class UnsupportedProvider:
    name = "sina"

    def get_breadth(self):
        raise ProviderError("unsupported")


class BoomProvider:
    name = "alpha"

    def get_breadth(self):
        raise RuntimeError("alpha boom")


class BreadthProvider:
    name = "beta"

    def __init__(self, result: dict | None = None):
        self.calls = 0
        self.result = dict(_SAMPLE if result is None else result)

    def get_breadth(self):
        self.calls += 1
        return dict(self.result)


class FakeFrame:
    """最小 DataFrame 替身：只需要 ``columns`` 与 ``to_dict("records")``。"""

    def __init__(self, records, columns=None):
        records = list(records)
        if columns is None:
            columns = []
            for record in records:
                for key in record:
                    if key not in columns:
                        columns.append(key)
        self.columns = list(columns)
        self._records = records

    def to_dict(self, orient="records"):
        assert orient == "records"
        return [dict(record) for record in self._records]


class FakeAk:
    def __init__(self, frame=None, error=None):
        self.frame = frame
        self.error = error

    def stock_zh_a_spot_em(self):
        if self.error is not None:
            raise self.error
        return self.frame


@pytest.fixture(autouse=True)
def _clean_cache():
    manager.clear_cache()
    yield
    manager.clear_cache()


def _silence_health(monkeypatch) -> list:
    calls: list[tuple[str, tuple]] = []
    monkeypatch.setattr(manager.health_store, "get_health", lambda *a, **k: None)
    monkeypatch.setattr(
        manager.health_store,
        "record_success",
        lambda *a, **k: calls.append(("success", a)),
    )
    monkeypatch.setattr(
        manager.health_store,
        "record_failure",
        lambda *a, **k: calls.append(("failure", a)),
    )
    return calls


# ---- DataSourceManager ----


def test_unsupported_provider_is_skipped_without_health(monkeypatch):
    calls = _silence_health(monkeypatch)
    provider = BreadthProvider()
    mgr = manager.DataSourceManager([UnsupportedProvider(), provider])

    assert mgr.get_breadth() == _SAMPLE
    assert provider.calls == 1
    assert [call for call in calls if call[0] == "failure"] == []
    assert calls[0][1][:2] == ("beta", "breadth")


def test_unsupported_only_returns_empty_without_health(monkeypatch):
    calls = _silence_health(monkeypatch)
    mgr = manager.DataSourceManager([UnsupportedProvider()])

    assert mgr.get_breadth() == {}
    assert calls == []


def test_all_providers_fail_returns_empty_without_raising(monkeypatch):
    calls = _silence_health(monkeypatch)
    mgr = manager.DataSourceManager([BoomProvider()])

    assert mgr.get_breadth() == {}

    failures = [call for call in calls if call[0] == "failure"]
    assert len(failures) == 1
    assert failures[0][1][0] == "alpha"
    assert isinstance(failures[0][1][2], RuntimeError)


def test_failure_falls_back_to_next_provider(monkeypatch):
    calls = _silence_health(monkeypatch)
    mgr = manager.DataSourceManager([BoomProvider(), BreadthProvider()])

    assert mgr.get_breadth() == _SAMPLE

    kinds = [call[0] for call in calls]
    assert kinds == ["failure", "success"]
    assert calls[0][1][0] == "alpha"
    assert calls[1][1][0] == "beta"


def test_cache_skips_provider_for_60s(monkeypatch):
    _silence_health(monkeypatch)
    monkeypatch.setattr(manager, "DATA_BREADTH_CACHE_SECONDS", 60)
    provider = BreadthProvider()
    mgr = manager.DataSourceManager([provider])

    first = mgr.get_breadth()
    first["up"] = 999  # 调用方改动不应污染缓存

    second = mgr.get_breadth()

    assert provider.calls == 1
    assert second["up"] == _SAMPLE["up"]


def test_cache_expires_after_ttl(monkeypatch):
    _silence_health(monkeypatch)
    monkeypatch.setattr(manager, "DATA_BREADTH_CACHE_SECONDS", 0.5)
    clock = {"now": 1000.0}
    monkeypatch.setattr(manager.time, "monotonic", lambda: clock["now"])

    provider = BreadthProvider()
    mgr = manager.DataSourceManager([provider])

    mgr.get_breadth()
    clock["now"] = 1000.4  # 仍在 TTL 内
    mgr.get_breadth()
    assert provider.calls == 1

    clock["now"] = 1000.6  # 已过期
    mgr.get_breadth()
    assert provider.calls == 2


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_breadth_health_is_persisted(pg_conn, monkeypatch):
    use_pg(monkeypatch, manager.health_store, pg_conn)
    mgr = manager.DataSourceManager([BoomProvider(), BreadthProvider()])

    assert mgr.get_breadth() == _SAMPLE

    health = {
        (row["provider"], row["api_name"]): row for row in mgr.health()
    }
    assert health[("alpha", "breadth")]["consecutive_failures"] == 1
    assert "alpha boom" in health[("alpha", "breadth")]["last_error"]
    assert health[("beta", "breadth")]["last_success_at"] is not None


# ---- AkshareProvider ----


def _provider_with(frame=None, error=None) -> akshare_ext.AkshareProvider:
    fake = FakeAk(frame=frame, error=error)
    return akshare_ext.AkshareProvider(), fake


def test_provider_builds_breadth_from_snapshot(monkeypatch):
    frame = FakeFrame(
        [
            {"最新价": 10.0, "涨跌幅": 10.0, "成交额": 1000.0},
            {"最新价": 5.0, "涨跌幅": -2.0, "成交额": 500.0},
            {"最新价": 0, "涨跌幅": 3.0, "成交额": 100.0},
            {"最新价": None, "涨跌幅": 4.0, "成交额": 200.0},
            {"最新价": 8.0, "涨跌幅": None, "成交额": 300.0},
        ]
    )
    provider, fake = _provider_with(frame=frame)
    monkeypatch.setattr(akshare_ext, "_ak", lambda: fake)

    out = provider.get_breadth()

    # 停牌/无现价行被过滤；涨跌幅为 None 的行仍计入成交额。
    assert out["up"] == 1
    assert out["down"] == 1
    assert out["flat"] == 0
    assert out["total"] == 2
    assert out["limit_up"] == 1
    assert out["limit_down"] == 0
    assert out["up_ratio"] == 0.5
    assert out["median_change_pct"] == 4.0
    assert out["total_amount"] == 1800.0


def test_provider_accepts_column_aliases(monkeypatch):
    frame = FakeFrame(
        [
            {"现价": 10.0, "涨跌幅度": 9.9, "成交金额": 1000.0},
            {"现价": 3.0, "涨跌幅度": -11.0, "成交金额": 2000.0},
        ]
    )
    provider, fake = _provider_with(frame=frame)
    monkeypatch.setattr(akshare_ext, "_ak", lambda: fake)

    out = provider.get_breadth()

    assert out["up"] == 1
    assert out["down"] == 1
    assert out["limit_up"] == 1
    assert out["limit_down"] == 1
    assert out["total_amount"] == 3000.0


def test_provider_empty_frame_returns_zeros(monkeypatch):
    frame = FakeFrame([], columns=["最新价", "涨跌幅", "成交额"])
    provider, fake = _provider_with(frame=frame)
    monkeypatch.setattr(akshare_ext, "_ak", lambda: fake)

    assert provider.get_breadth() == {
        "up": 0,
        "down": 0,
        "flat": 0,
        "limit_up": 0,
        "limit_down": 0,
        "total": 0,
        "up_ratio": None,
        "median_change_pct": None,
        "total_amount": 0.0,
    }


def test_provider_missing_change_column_is_breaker_error(monkeypatch):
    frame = FakeFrame([{"最新价": 10.0, "成交额": 1000.0}])
    provider, fake = _provider_with(frame=frame)
    monkeypatch.setattr(akshare_ext, "_ak", lambda: fake)

    with pytest.raises(ProviderError) as excinfo:
        provider.get_breadth()

    assert excinfo.value.counts_for_breaker is True
    assert "涨跌幅" in str(excinfo.value)


def test_provider_upstream_error_is_breaker_error(monkeypatch):
    provider, fake = _provider_with(error=RuntimeError("network down"))
    monkeypatch.setattr(akshare_ext, "_ak", lambda: fake)

    with pytest.raises(ProviderError) as excinfo:
        provider.get_breadth()

    assert excinfo.value.counts_for_breaker is True
    assert "network down" in str(excinfo.value)
