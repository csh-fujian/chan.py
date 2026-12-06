"""数据中心接口：权限、健康读取、熔断重置与行情透传。

无 PG 时健康接口返回 ``[]``、重置熔断返回 503；写接口需 ``manage`` 权限。
"""

from __future__ import annotations

import pytest

from WebAPI.data import health_store, manager as data_manager
from WebAPI.routers import data as data_router

pytestmark = pytest.mark.anyio


async def test_endpoints_require_menu_data(client, viewer_header):
    resp = await client.get("/api/data/sources/health", headers=viewer_header)
    assert resp.status_code == 403

    resp = await client.get(
        "/api/data/quotes?codes=sz.000001", headers=viewer_header
    )
    assert resp.status_code == 403

    resp = await client.post(
        "/api/data/sources/tencent/quotes/reset-breaker",
        headers=viewer_header,
    )
    assert resp.status_code == 403


async def test_health_returns_rows(client, user_header, monkeypatch):
    class FakeManager:
        def health(self):
            return [
                {
                    "provider": "tencent",
                    "api_name": "quotes",
                    "consecutive_failures": 1,
                }
            ]

    monkeypatch.setattr(
        data_router.manager, "get_manager", lambda: FakeManager()
    )

    resp = await client.get("/api/data/sources/health", headers=user_header)

    assert resp.status_code == 200
    assert resp.json() == [
        {"provider": "tencent", "api_name": "quotes", "consecutive_failures": 1}
    ]


async def test_health_is_empty_without_pg(client, user_header, monkeypatch):
    monkeypatch.setattr(data_router, "PG_DSN", "")
    monkeypatch.setattr(health_store, "_get_pg_conn", lambda: None)
    monkeypatch.setattr(data_manager, "_MANAGER", None)

    resp = await client.get("/api/data/sources/health", headers=user_header)

    assert resp.status_code == 200
    assert resp.json() == []


async def test_quotes_returns_quotes_and_provider(
    client, user_header, monkeypatch
):
    captured: dict = {}

    class FakeManager:
        def get_quotes(self, codes):
            captured["codes"] = list(codes)
            return {
                "sz.000001": {
                    "code": "sz.000001",
                    "price": 10.0,
                    "provider": "tencent",
                }
            }

    monkeypatch.setattr(
        data_router.manager, "get_manager", lambda: FakeManager()
    )

    resp = await client.get(
        "/api/data/quotes?codes=sz.000001,%20sh.600000", headers=user_header
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "tencent"
    assert body["quotes"]["sz.000001"]["price"] == 10.0
    assert captured["codes"] == ["sz.000001", "sh.600000"]


async def test_quotes_without_codes_returns_empty(client, user_header):
    resp = await client.get("/api/data/quotes", headers=user_header)

    assert resp.status_code == 200
    assert resp.json() == {"quotes": {}, "provider": None}


async def test_reset_breaker_requires_pg(client, user_header, monkeypatch):
    monkeypatch.setattr(data_router, "PG_DSN", "")

    resp = await client.post(
        "/api/data/sources/tencent/quotes/reset-breaker",
        headers=user_header,
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "PG 未配置"


async def test_reset_breaker_pg_unreachable_returns_503(
    client, user_header, monkeypatch
):
    monkeypatch.setattr(data_router, "PG_DSN", "postgresql://unused")
    monkeypatch.setattr(data_router.health_store, "is_available", lambda: False)

    resp = await client.post(
        "/api/data/sources/tencent/quotes/reset-breaker",
        headers=user_header,
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "PG 不可达"


async def test_reset_breaker_success_and_missing(
    client, user_header, monkeypatch
):
    monkeypatch.setattr(data_router, "PG_DSN", "postgresql://unused")
    monkeypatch.setattr(data_router.health_store, "is_available", lambda: True)
    captured: dict = {}

    class FakeManager:
        def reset(self, provider, api_name):
            captured["args"] = (provider, api_name)
            return provider == "tencent"

    monkeypatch.setattr(
        data_router.manager, "get_manager", lambda: FakeManager()
    )

    ok = await client.post(
        "/api/data/sources/tencent/quotes/reset-breaker",
        headers=user_header,
    )
    assert ok.status_code == 200
    assert ok.json() == {"success": True}
    assert captured["args"] == ("tencent", "quotes")

    missing = await client.post(
        "/api/data/sources/sina/quotes/reset-breaker",
        headers=user_header,
    )
    assert missing.status_code == 404


async def test_quotes_rejects_more_than_200_codes(
    client, user_header, monkeypatch
):
    class FakeManager:
        def get_quotes(self, codes):
            raise AssertionError("超过上限不应调用管理器")

    monkeypatch.setattr(
        data_router.manager, "get_manager", lambda: FakeManager()
    )
    codes = ",".join(f"sz.{index:06d}" for index in range(1, 202))

    resp = await client.get(f"/api/data/quotes?codes={codes}", headers=user_header)

    assert resp.status_code == 422


async def test_quotes_accepts_exactly_200_codes(
    client, user_header, monkeypatch
):
    seen: list[int] = []

    class FakeManager:
        def get_quotes(self, codes):
            seen.append(len(codes))
            return {}

    monkeypatch.setattr(
        data_router.manager, "get_manager", lambda: FakeManager()
    )
    codes = ",".join(f"sz.{index:06d}" for index in range(1, 201))

    resp = await client.get(f"/api/data/quotes?codes={codes}", headers=user_header)

    assert resp.status_code == 200
    assert seen == [200]
