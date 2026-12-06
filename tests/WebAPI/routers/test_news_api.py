"""新闻接口契约：登录可读、代码归一、limit 截断、刷新需 menu:data 与参数夹取。"""

from __future__ import annotations

import pytest

from WebAPI.news import news_store
from WebAPI.routers import news as news_router

pytestmark = pytest.mark.anyio


def _row(title: str = "公告") -> dict:
    return {
        "id": 1,
        "source": "eastmoney",
        "market": "cn",
        "code": "sz.000001",
        "title": title,
        "url": "https://example.com/1",
        "published_at": 1764892800000,
        "summary": title,
        "content_hash": "hash",
        "raw": {},
        "created_at": 1764892800000,
    }


async def test_news_list_requires_login(client):
    resp = await client.get("/api/news")

    assert resp.status_code == 401


async def test_news_list_available_to_any_logged_in_user(client, viewer_header, monkeypatch):
    seen: dict = {}

    def fake_list(**kwargs):
        seen.update(kwargs)
        return [_row()]

    monkeypatch.setattr(news_store, "list_news", fake_list)

    resp = await client.get("/api/news", headers=viewer_header)

    assert resp.status_code == 200
    assert resp.json()[0]["title"] == "公告"
    assert seen["code"] == ""
    assert seen["limit"] == 100


async def test_news_list_normalizes_code_and_clamps_limit(client, viewer_header, monkeypatch):
    seen: dict = {}

    def fake_list(**kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(news_store, "list_news", fake_list)

    resp = await client.get(
        "/api/news?code=000001&source=eastmoney&date_from=2026-12-01"
        "&date_to=2026-12-06&limit=100000",
        headers=viewer_header,
    )

    assert resp.status_code == 200
    assert seen == {
        "code": "sz.000001",
        "source": "eastmoney",
        "date_from": "2026-12-01",
        "date_to": "2026-12-06",
        "limit": 500,
    }


async def test_news_list_invalid_code_returns_empty(client, viewer_header, monkeypatch):
    monkeypatch.setattr(
        news_store, "list_news", lambda **kwargs: pytest.fail("非法代码不应查询")
    )

    resp = await client.get("/api/news?code=not-a-code", headers=viewer_header)

    assert resp.status_code == 200
    assert resp.json() == []


async def test_news_refresh_requires_menu_data(client, viewer_header):
    resp = await client.post("/api/news/refresh", json={"codes": []}, headers=viewer_header)

    assert resp.status_code == 403


async def test_news_refresh_without_pg_returns_503(client, user_header, monkeypatch):
    monkeypatch.setattr(news_router, "PG_DSN", "")
    monkeypatch.setattr(
        news_router.task_manager, "record", lambda *a, **k: pytest.fail("不应执行")
    )

    resp = await client.post("/api/news/refresh", json={}, headers=user_header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"


async def test_news_refresh_pg_unreachable_returns_503(
    client, user_header, monkeypatch
):
    monkeypatch.setattr(news_router, "PG_DSN", "postgresql://test/db")
    monkeypatch.setattr(news_store, "is_available", lambda: False)
    monkeypatch.setattr(
        news_router.task_manager, "record", lambda *a, **k: pytest.fail("不应执行")
    )

    resp = await client.post("/api/news/refresh", json={}, headers=user_header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库不可用"


async def test_news_refresh_clamps_codes_and_days(client, user_header, monkeypatch):
    monkeypatch.setattr(news_router, "PG_DSN", "postgresql://test/db")
    monkeypatch.setattr(news_store, "is_available", lambda: True)
    captured: dict = {}

    def fake_refresh(codes=None, days=None):
        captured["codes"] = codes
        captured["days"] = days
        return {"fetched": 2, "inserted": 1, "failed_dates": []}

    monkeypatch.setattr(news_router.news_service, "refresh", fake_refresh)

    def fake_record(kind, fn, params=None):
        captured["kind"] = kind
        captured["params"] = params
        captured["result"] = fn(0)
        return {"id": 1, "kind": kind, "status": "succeeded"}

    monkeypatch.setattr(news_router.task_manager, "record", fake_record)

    codes = [f"sz.{index:06d}" for index in range(1, 13)]
    resp = await client.post(
        "/api/news/refresh",
        json={"codes": codes, "days": 99},
        headers=user_header,
    )

    assert resp.status_code == 200
    assert resp.json() == {"fetched": 2, "inserted": 1, "failed_dates": []}
    assert captured["kind"] == "news_fetch"
    assert captured["params"] == {"codes": codes[:10], "days": 7}
    assert captured["codes"] == codes[:10]
    assert captured["days"] == 7
    assert captured["result"] == {"fetched": 2, "inserted": 1, "failed_dates": []}


async def test_news_refresh_clamps_days_lower_bound(client, user_header, monkeypatch):
    monkeypatch.setattr(news_router, "PG_DSN", "postgresql://test/db")
    monkeypatch.setattr(news_store, "is_available", lambda: True)
    captured: dict = {}

    def fake_refresh(codes=None, days=None):
        captured["days"] = days
        return {"fetched": 0, "inserted": 0, "failed_dates": []}

    monkeypatch.setattr(news_router.news_service, "refresh", fake_refresh)
    monkeypatch.setattr(
        news_router.task_manager,
        "record",
        lambda kind, fn, params=None: (fn(0), {"id": 1})[0],
    )

    resp = await client.post(
        "/api/news/refresh", json={"codes": [], "days": 0}, headers=user_header
    )

    assert resp.status_code == 200
    assert captured["days"] == 1
