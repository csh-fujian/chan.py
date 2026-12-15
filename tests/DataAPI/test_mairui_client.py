# -*- coding: utf-8 -*-
"""麦蕊 HTTP 客户端测试：错误码映射、退避重试、限速与不记证书。

全部用 monkeypatch 替换 ``requests`` 调用，不触网。
"""

from __future__ import annotations

import logging
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests

from ChanAnalyse.DataAPI import mairui_client
from ChanAnalyse.DataAPI.mairui_client import MairuiClient, MairuiError

LICENCE = "TEST-LIC-9F96-SECRET-0C7F"


class FakeResponse:
    """最小 requests.Response 替身。"""

    def __init__(self, status_code: int = 200, json_data=None, text: str = ""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text else ("" if json_data is None else "json")

    def json(self):
        if self._json_data is None:
            raise ValueError("response is not JSON")
        return self._json_data


class FakeSession:
    """按顺序返回预设响应，并记录每次请求的时刻。"""

    def __init__(self, responses, clock=None):
        self._responses = list(responses)
        self._clock = clock
        self.calls = 0
        self.times: list = []

    def get(self, url, **kwargs):
        self.calls += 1
        if self._clock is not None:
            self.times.append(self._clock["t"])
        if not self._responses:
            raise AssertionError("unexpected extra HTTP call")
        return self._responses.pop(0)


def make_client(monkeypatch, responses, *, min_interval=0.0, clock=None):
    client = MairuiClient(LICENCE, min_interval=min_interval)
    session = FakeSession(responses, clock=clock)
    monkeypatch.setattr(client, "_session", session)
    return client, session


def patch_sleep(monkeypatch):
    """替换模块级 sleep，记录退避时长且不真睡。"""
    sleeps: list[float] = []
    monkeypatch.setattr(mairui_client, "_sleep", lambda seconds: sleeps.append(seconds))
    return sleeps


def test_maps_101_to_non_retryable(monkeypatch):
    sleeps = patch_sleep(monkeypatch)
    client, session = make_client(
        monkeypatch,
        [FakeResponse(200, text="101:当日调用次数已超限")],
    )

    with pytest.raises(MairuiError) as exc:
        client.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE)

    assert exc.value.code == 101
    assert exc.value.retryable is False
    assert session.calls == 1
    assert sleeps == []


def test_maps_102_to_non_retryable(monkeypatch):
    sleeps = patch_sleep(monkeypatch)
    client, session = make_client(
        monkeypatch,
        [FakeResponse(200, text="102:证书无效")],
    )

    with pytest.raises(MairuiError) as exc:
        client.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE)

    assert exc.value.code == 102
    assert exc.value.retryable is False
    assert session.calls == 1
    assert sleeps == []


def test_maps_103_and_429_to_retryable(monkeypatch):
    sleeps = patch_sleep(monkeypatch)

    client_103, session_103 = make_client(
        monkeypatch, [FakeResponse(200, text="103:服务繁忙，请稍后再试")] * 4
    )
    with pytest.raises(MairuiError) as exc_103:
        client_103.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE)
    assert exc_103.value.code == 103
    assert exc_103.value.retryable is True
    assert session_103.calls == 4
    assert sleeps == [5.0, 10.0, 20.0]

    sleeps.clear()
    client_429, session_429 = make_client(
        monkeypatch, [FakeResponse(429, text="429 Too Many Requests")] * 4
    )
    with pytest.raises(MairuiError) as exc_429:
        client_429.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE)
    assert exc_429.value.code == 429
    assert exc_429.value.retryable is True
    assert session_429.calls == 4
    assert sleeps == [5.0, 10.0, 20.0]


def test_maps_108_and_403_to_non_retryable(monkeypatch):
    sleeps = patch_sleep(monkeypatch)

    client_108, session_108 = make_client(
        monkeypatch, [FakeResponse(200, text="108:未开通或已过期的量化Pro增强包")]
    )
    with pytest.raises(MairuiError) as exc_108:
        client_108.get("/hsstock/pro/latest/000001.SZ/1/n/" + LICENCE, pro=True)
    assert exc_108.value.code == 108
    assert exc_108.value.retryable is False
    assert session_108.calls == 1

    client_403, session_403 = make_client(
        monkeypatch, [FakeResponse(403, text="403 因子模块未开通，请加购量化Pro增强包或麦蕊因子包")]
    )
    with pytest.raises(MairuiError) as exc_403:
        client_403.get("/factor/list/" + LICENCE, pro=True)
    assert exc_403.value.code == 403
    assert exc_403.value.retryable is False
    assert session_403.calls == 1

    assert sleeps == []


def test_retries_on_503_then_succeeds(monkeypatch):
    sleeps = patch_sleep(monkeypatch)
    payload = [{"t": "2026-12-11", "c": 12.1}]
    client, session = make_client(
        monkeypatch,
        [
            FakeResponse(503, text="503 Service Unavailable"),
            FakeResponse(503, text="503 Service Unavailable"),
            FakeResponse(200, json_data=payload),
        ],
    )

    assert client.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE) == payload
    assert session.calls == 3
    assert sleeps == [5.0, 10.0]


def test_gives_up_after_max_attempts(monkeypatch):
    sleeps = patch_sleep(monkeypatch)
    client, session = make_client(
        monkeypatch, [FakeResponse(503, text="503 Service Unavailable")] * 4
    )

    with pytest.raises(MairuiError) as exc:
        client.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE)

    assert exc.value.code == 503
    assert exc.value.retryable is True
    assert session.calls == 4  # 首次 + 3 次重试
    assert sleeps == [5.0, 10.0, 20.0]


def test_enforces_min_interval_between_calls(monkeypatch):
    clock = {"t": 1000.0}
    sleeps: list[float] = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["t"] += seconds

    monkeypatch.setattr(mairui_client, "_sleep", fake_sleep)
    monkeypatch.setattr(mairui_client, "_monotonic", lambda: clock["t"])

    client, session = make_client(
        monkeypatch,
        [FakeResponse(200, json_data=[]), FakeResponse(200, json_data=[])],
        min_interval=0.2,
        clock=clock,
    )

    client.get("/tcalendar/list/2026/")
    client.get("/tcalendar/list/2026/")

    assert session.calls == 2
    # 第二次请求必须在上次请求至少 0.2s 之后发生
    assert session.times[1] - session.times[0] >= 0.2 - 1e-9
    assert sum(sleeps) >= 0.2 - 1e-9


def test_never_logs_licence(monkeypatch, caplog):
    patch_sleep(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="mairui")

    client, _ = make_client(
        monkeypatch,
        [
            FakeResponse(200, json_data=[{"t": "2026-12-11"}]),
            FakeResponse(200, text="102:证书无效"),
        ],
    )

    path_with_licence = "/hsstock/history/000001.SZ/d/n/" + LICENCE
    client.get(path_with_licence)
    with pytest.raises(MairuiError) as exc:
        client.get(path_with_licence)

    assert LICENCE not in caplog.text
    assert LICENCE not in str(exc.value)
    # 日志确实记录了 path 与错误码
    assert "102" in caplog.text
    assert "/hsstock/history" in caplog.text


def test_429_with_json_error_body_stays_retryable(monkeypatch):
    """HTTP 429 + {"error": "Service Unavailable"} 必须仍可重试。"""
    sleeps = patch_sleep(monkeypatch)
    client, session = make_client(
        monkeypatch,
        [FakeResponse(429, json_data={"error": "Service Unavailable"})] * 4,
    )

    with pytest.raises(MairuiError) as exc:
        client.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE)

    assert exc.value.code == 429
    assert exc.value.retryable is True
    assert session.calls == 4
    assert sleeps == [5.0, 10.0, 20.0]


def test_permanent_url_error_is_not_retried(monkeypatch):
    sleeps = patch_sleep(monkeypatch)
    client = MairuiClient(LICENCE, min_interval=0.0)
    calls = []

    def boom(url, **kwargs):
        calls.append(url)
        raise requests.exceptions.MissingSchema("Invalid URL 'x': No scheme supplied")

    monkeypatch.setattr(client._session, "get", boom)

    with pytest.raises(MairuiError) as exc:
        client.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE)

    assert exc.value.retryable is False
    assert len(calls) == 1
    assert sleeps == []


def test_permanent_error_does_not_chain_original_exception(monkeypatch):
    """I-6：永久错误不能用 ``raise ... from exc`` 泄露含 licence 的原始异常链。"""
    client = MairuiClient(LICENCE, min_interval=0.0)

    def boom(url, **kwargs):
        # requests 的异常消息里通常带完整 URL（licence 就在 path 上）
        raise requests.exceptions.MissingSchema(f"Invalid URL {url!r}: No scheme supplied")

    monkeypatch.setattr(client._session, "get", boom)

    with pytest.raises(MairuiError) as exc:
        client.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE)

    assert exc.value.__cause__ is None
    assert str(exc.value.__cause__ or "") == ""
    assert LICENCE not in "".join(traceback.format_exception(exc.value))
    # 原始异常仍在 __context__，但被显式抑制，不会出现在 traceback 里
    assert exc.value.__suppress_context__ is True


def test_retries_zero_means_single_attempt(monkeypatch):
    """I-5：``retries=0`` 时内层不重试（灌数侧只保留外层退避）。"""
    sleeps = patch_sleep(monkeypatch)
    client = MairuiClient(LICENCE, min_interval=0.0, retries=0)
    session = FakeSession([FakeResponse(200, text="503:服务暂不可用")])
    monkeypatch.setattr(client, "_session", session)

    with pytest.raises(MairuiError) as exc:
        client.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE)

    assert exc.value.code == 503
    assert exc.value.retryable is True
    assert client.retries == 0
    assert session.calls == 1
    assert sleeps == []


def test_dependency_debug_loggers_suppressed():
    """urllib3 的 DEBUG 会打印含 licence 的完整 URL，必须在模块导入时压到 INFO。"""
    for name in ("urllib3", "urllib3.connectionpool", "urllib3.util.retry"):
        assert logging.getLogger(name).level == logging.INFO


def test_concurrent_requests_are_not_serialized_by_a_global_lock(monkeypatch):
    """多个线程必须能同时进入 HTTP 调用；否则并发拉取会被客户端锁退化成串行。"""
    client = MairuiClient(LICENCE, min_interval=0.0)
    barrier = threading.Barrier(4, timeout=3)
    calls: list[str] = []
    calls_lock = threading.Lock()

    class BarrierSession:
        def get(self, url, **kwargs):
            with calls_lock:
                calls.append(url)
            barrier.wait()
            return FakeResponse(200, json_data=[])

    monkeypatch.setattr(client, "_session", BarrierSession())

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: client.get("/hsstock/latest/000001.SZ/d/n/" + LICENCE),
                range(4),
            )
        )

    assert results == [[], [], [], []]
    assert len(calls) == 4


def test_default_max_qps_can_be_configured_by_env(monkeypatch):
    """默认 90 QPS（钻石版 6000/分钟留余量）；MAIRUI_MAX_QPS 可覆盖。"""
    monkeypatch.delenv("MAIRUI_MAX_QPS", raising=False)
    assert MairuiClient(LICENCE).max_qps == pytest.approx(90.0)

    monkeypatch.setenv("MAIRUI_MAX_QPS", "12.5")
    assert MairuiClient(LICENCE).max_qps == pytest.approx(12.5)
