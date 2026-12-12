# -*- coding: utf-8 -*-
"""``MairuiClient.post`` 测试：POST body、错误码、退避重试与不记证书。

全部用 monkeypatch 替换 ``requests`` 调用，不触网。POST 必须与 GET 共享
同一套语义（串行锁、限速、403 永久错误、5xx 可重试、licence 脱敏）。
"""

from __future__ import annotations

import logging

import pytest

from ChanAnalyse.DataAPI import mairui_client
from ChanAnalyse.DataAPI.mairui_client import MairuiClient, MairuiError

LICENCE = "TEST-LIC-POST-4B21-SECRET"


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
    """按顺序返回预设响应，并记录每次 POST 的 URL / kwargs。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self._responses:
            raise AssertionError("unexpected extra HTTP call")
        return self._responses.pop(0)

    def get(self, url, **kwargs):  # pragma: no cover - POST 测试不应走 GET
        raise AssertionError("post() 不应调用 session.get()")


def make_client(monkeypatch, responses, *, min_interval=0.0, retries=3):
    client = MairuiClient(LICENCE, min_interval=min_interval, retries=retries)
    session = FakeSession(responses)
    monkeypatch.setattr(client, "_session", session)
    return client, session


def patch_sleep(monkeypatch):
    """替换模块级 sleep，记录退避时长且不真睡。"""
    sleeps: list[float] = []
    monkeypatch.setattr(mairui_client, "_sleep", lambda seconds: sleeps.append(seconds))
    return sleeps


def test_post_returns_parsed_json(monkeypatch):
    payload = {"codes": ["600519"], "factor_ids": ["pe_ttm"], "trade_date": "20261211"}
    body = {
        "code": 200,
        "data": {"items": {"600519": {"pe_ttm": 8.84}}, "trade_date": "20261211"},
        "msg": "success",
    }
    client, session = make_client(monkeypatch, [FakeResponse(200, json_data=body)])

    assert client.post("/factor/batch/" + LICENCE, payload) == body
    assert len(session.calls) == 1


def test_post_sends_payload_as_json_body(monkeypatch):
    payload = {"codes": ["600519", "000001"], "factor_ids": ["pe_ttm"]}
    client, session = make_client(
        monkeypatch, [FakeResponse(200, json_data={"code": 200, "data": {}})]
    )

    client.post("/factor/batch/" + LICENCE, payload)

    url, kwargs = session.calls[0]
    assert url == "https://api.mairui.club/factor/batch/" + LICENCE
    assert kwargs["json"] == payload
    assert "data" not in kwargs  # 不能误发成 form 编码
    assert kwargs["allow_redirects"] is False


def test_post_403_is_non_retryable(monkeypatch):
    sleeps = patch_sleep(monkeypatch)
    client, session = make_client(
        monkeypatch,
        [FakeResponse(403, text="403 因子模块未开通，请加购量化Pro增强包或麦蕊因子包")],
    )

    with pytest.raises(MairuiError) as exc:
        client.post("/factor/batch/" + LICENCE, {"codes": [], "factor_ids": []})

    assert exc.value.code == 403
    assert exc.value.retryable is False
    assert len(session.calls) == 1  # 不重试
    assert sleeps == []


def test_post_retries_5xx_then_succeeds(monkeypatch):
    sleeps = patch_sleep(monkeypatch)
    body = {"code": 200, "data": {"items": {}, "trade_date": "20261211"}}
    client, session = make_client(
        monkeypatch,
        [
            FakeResponse(503, text="503 Service Unavailable"),
            FakeResponse(503, text="503 Service Unavailable"),
            FakeResponse(200, json_data=body),
        ],
    )

    assert client.post("/factor/batch/" + LICENCE, {"codes": []}) == body
    assert len(session.calls) == 3
    assert sleeps == [5.0, 10.0]


def test_post_raises_parsed_business_error(monkeypatch):
    """HTTP 200 但响应体以 ``107:`` 开头时，必须解析成不可重试的 MairuiError。"""
    sleeps = patch_sleep(monkeypatch)
    client, session = make_client(
        monkeypatch, [FakeResponse(200, text="107:请求过于频繁")]
    )

    with pytest.raises(MairuiError) as exc:
        client.post("/factor/batch/" + LICENCE, {"codes": []})

    assert exc.value.code == 107
    assert exc.value.retryable is False
    assert len(session.calls) == 1
    assert sleeps == []


def test_post_error_never_logs_licence(monkeypatch, caplog):
    patch_sleep(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="mairui")
    client, _ = make_client(monkeypatch, [FakeResponse(403, text="403 未加购")])

    path = "/factor/batch/" + LICENCE
    with pytest.raises(MairuiError) as exc:
        client.post(path, {"codes": []})

    assert LICENCE not in caplog.text
    assert LICENCE not in str(exc.value)
    assert "403" in caplog.text
