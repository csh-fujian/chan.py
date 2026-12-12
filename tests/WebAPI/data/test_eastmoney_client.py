"""东财 HTTP 客户端契约：IPv4 开关、控频串行、指数退避与响应校验。

全部用例 monkeypatch ``requests.get`` 与时钟/睡眠，不发起真实网络请求。
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from WebAPI.data.providers import eastmoney_client
from WebAPI.data.providers.eastmoney_client import EastmoneyClient, EastmoneyError

_ORIGINAL_ALLOWED_GAI_FAMILY = eastmoney_client.connection.allowed_gai_family


class FakeResponse:
    """最小 requests.Response 替身（只用到 status_code 与 json()）。"""

    def __init__(self, status_code: int = 200, payload=None, json_error=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error
        self.text = text

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class FakeClock:
    """可推进的单调时钟；``sleep`` 同时记录并推进时间。"""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _use_clock(monkeypatch, clock: FakeClock) -> None:
    monkeypatch.setattr(eastmoney_client, "_clock", clock.monotonic)
    monkeypatch.setattr(eastmoney_client, "_sleep", clock.sleep)


def _serve(monkeypatch, *responses):
    """依次返回给定的响应；最后一个响应会被重复使用。记录调用。"""
    calls: list[dict] = []
    queue = list(responses)

    def fake_get(url, params=None, timeout=None, headers=None, **kwargs):
        calls.append({"url": url, "params": params, "timeout": timeout})
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    monkeypatch.setattr(eastmoney_client.requests, "get", fake_get)
    return calls


def _payload(**data):
    return {"rc": 0, "data": data}


@pytest.fixture(autouse=True)
def isolate_global_state(monkeypatch):
    """隔离 IPv4 全局钩子与真实睡眠，避免测试污染 urllib3 或等 5 秒。"""
    stub = SimpleNamespace(allowed_gai_family=_ORIGINAL_ALLOWED_GAI_FAMILY)
    monkeypatch.setattr(eastmoney_client, "connection", stub)
    monkeypatch.setattr(eastmoney_client, "_IPV4_INSTALLED", False)
    monkeypatch.setattr(eastmoney_client, "_IPV4_ORIGINAL", None)
    monkeypatch.setattr(eastmoney_client, "_sleep", lambda seconds: None)
    yield stub


def test_enforces_min_interval(monkeypatch):
    clock = FakeClock()
    _use_clock(monkeypatch, clock)
    _serve(monkeypatch, FakeResponse(payload=_payload(ok=True)))

    client = EastmoneyClient(min_interval=2.0, force_ipv4=False)
    for _ in range(3):
        client.get("https://push2his.eastmoney.com/api/qt/stock/kline/get")

    # 第 1 次不等待；之后每次都在上一次完成后补足 2 秒。
    assert clock.sleeps == [pytest.approx(2.0), pytest.approx(2.0)]


def test_serializes_concurrent_calls(monkeypatch):
    state = {"active": 0, "max": 0}
    guard = threading.Lock()

    def fake_get(url, params=None, timeout=None, headers=None, **kwargs):
        with guard:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.02)  # 给其它线程制造重叠机会（真实时间，非被测时钟）。
        with guard:
            state["active"] -= 1
        return FakeResponse(payload=_payload(ok=True))

    monkeypatch.setattr(eastmoney_client.requests, "get", fake_get)
    client = EastmoneyClient(min_interval=0.0, force_ipv4=False)
    barrier = threading.Barrier(4)
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker():
        try:
            barrier.wait()
            results.append(client.get("https://example.test/kline"))
        except BaseException as exc:  # pragma: no cover - 失败时帮助定位
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(results) == 4
    # 锁必须覆盖「控频 + 发请求」，不能只锁等待逻辑。
    assert state["max"] == 1


def test_retries_on_429_then_succeeds(monkeypatch):
    clock = FakeClock()
    _use_clock(monkeypatch, clock)
    calls = _serve(
        monkeypatch,
        FakeResponse(429),
        FakeResponse(payload=_payload(value=1)),
    )

    result = EastmoneyClient(min_interval=0.0, force_ipv4=False).get(
        "https://example.test/kline"
    )

    assert result == _payload(value=1)
    assert len(calls) == 2
    assert clock.sleeps == [pytest.approx(5.0)]


def test_gives_up_after_max_retries(monkeypatch):
    clock = FakeClock()
    _use_clock(monkeypatch, clock)
    calls = _serve(monkeypatch, FakeResponse(429))

    client = EastmoneyClient(min_interval=0.0, max_retries=3, force_ipv4=False)
    with pytest.raises(EastmoneyError) as excinfo:
        client.get("https://example.test/kline")

    assert excinfo.value.retryable is True
    # 首次 + 3 次重试 = 4 次请求；退避 5s → 10s → 20s。
    assert len(calls) == 4
    assert clock.sleeps == [
        pytest.approx(5.0),
        pytest.approx(10.0),
        pytest.approx(20.0),
    ]


def test_non_retryable_4xx_not_retried(monkeypatch):
    clock = FakeClock()
    _use_clock(monkeypatch, clock)
    calls = _serve(monkeypatch, FakeResponse(404))

    with pytest.raises(EastmoneyError) as excinfo:
        EastmoneyClient(min_interval=0.0, force_ipv4=False).get(
            "https://example.test/kline"
        )

    assert excinfo.value.retryable is False
    assert len(calls) == 1
    assert clock.sleeps == []


def test_non_json_raises_non_retryable(monkeypatch):
    calls = _serve(
        monkeypatch, FakeResponse(json_error=ValueError("not json"))
    )

    with pytest.raises(EastmoneyError) as excinfo:
        EastmoneyClient(min_interval=0.0, force_ipv4=False).get(
            "https://example.test/kline"
        )

    assert excinfo.value.retryable is False
    assert len(calls) == 1


def test_missing_data_key_raises(monkeypatch):
    calls = _serve(monkeypatch, FakeResponse(payload={"rc": 0, "message": "x"}))

    with pytest.raises(EastmoneyError, match="data") as excinfo:
        EastmoneyClient(min_interval=0.0, force_ipv4=False).get(
            "https://example.test/kline"
        )

    assert excinfo.value.retryable is False
    assert len(calls) == 1


def test_ipv4_install_sets_allowed_gai_family(monkeypatch, isolate_global_state):
    monkeypatch.delenv("EASTMONEY_FORCE_IPV4", raising=False)
    stub = isolate_global_state
    original = stub.allowed_gai_family

    client = EastmoneyClient(min_interval=0.0)
    assert client.force_ipv4 is True
    installed = stub.allowed_gai_family
    assert installed is eastmoney_client._ipv4_only
    assert installed() == socket.AF_INET

    # 幂等：重复安装不改变状态，也不会把已安装值当成「原值」。
    eastmoney_client.install_ipv4()
    assert stub.allowed_gai_family is installed

    eastmoney_client.uninstall_ipv4()
    assert stub.allowed_gai_family is original
    # 幂等：重复卸载无副作用。
    eastmoney_client.uninstall_ipv4()
    assert stub.allowed_gai_family is original


def test_ipv4_disabled_by_env(monkeypatch, isolate_global_state):
    monkeypatch.setenv("EASTMONEY_FORCE_IPV4", "0")
    stub = isolate_global_state
    original = stub.allowed_gai_family

    client = EastmoneyClient(min_interval=0.0)

    assert client.force_ipv4 is False
    assert stub.allowed_gai_family is original
    assert eastmoney_client._IPV4_INSTALLED is False


def test_no_response_body_in_logs(caplog, monkeypatch):
    marker = "BODY-SECRET-" + "z" * 5000
    clock = FakeClock()
    _use_clock(monkeypatch, clock)
    _serve(monkeypatch, FakeResponse(429, text=marker))
    caplog.set_level(logging.DEBUG, logger="data.eastmoney")

    client = EastmoneyClient(min_interval=0.0, max_retries=1, force_ipv4=False)
    with pytest.raises(EastmoneyError):
        client.get("https://example.test/kline")

    assert "BODY-SECRET" not in caplog.text
    assert "z" * 50 not in caplog.text
    # 仍保留可诊断信息（状态码），只是不含响应体。
    assert "429" in caplog.text


def test_retries_on_connection_error(monkeypatch):
    """连接错误（非 HTTP 状态）同样可重试。"""
    clock = FakeClock()
    _use_clock(monkeypatch, clock)
    calls: list[int] = []

    def fake_get(url, params=None, timeout=None, headers=None, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise requests.ConnectionError("connection reset")
        return FakeResponse(payload=_payload(ok=True))

    monkeypatch.setattr(eastmoney_client.requests, "get", fake_get)

    result = EastmoneyClient(min_interval=0.0, force_ipv4=False).get(
        "https://example.test/kline"
    )

    assert result == _payload(ok=True)
    assert len(calls) == 2
    assert clock.sleeps == [pytest.approx(5.0)]
