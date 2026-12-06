"""复盘接口契约：读 menu:review、生成 menu:review、无 PG 写 503、空历史 404。"""

from __future__ import annotations

import pytest

from WebAPI.routers import review as review_router

pytestmark = pytest.mark.anyio

ROW = {
    "id": 7,
    "trade_date": "2026-12-05",
    "market": "cn",
    "payload": {"indices": []},
    "markdown": "# 复盘",
    "llm_used": False,
    "created_at": 1764892800000,
}


async def test_review_latest_empty_returns_404(client, user_header, monkeypatch):
    monkeypatch.setattr(
        review_router.review_store, "list_reviews", lambda **kwargs: []
    )

    resp = await client.get("/api/review/latest", headers=user_header)

    assert resp.status_code == 404


async def test_review_latest_returns_newest(client, user_header, monkeypatch):
    seen: dict = {}

    def fake_list(**kwargs):
        seen.update(kwargs)
        return [ROW]

    monkeypatch.setattr(review_router.review_store, "list_reviews", fake_list)

    resp = await client.get("/api/review/latest?market=cn", headers=user_header)

    assert resp.status_code == 200
    assert resp.json() == ROW
    assert seen == {"market": "cn", "limit": 1}


async def test_review_list_filters_and_clamps_limit(client, user_header, monkeypatch):
    seen: dict = {}

    def fake_list(**kwargs):
        seen.update(kwargs)
        return [ROW]

    monkeypatch.setattr(review_router.review_store, "list_reviews", fake_list)

    resp = await client.get(
        "/api/review?from=2026-12-01&to=2026-12-05&market=cn&limit=9999",
        headers=user_header,
    )

    assert resp.status_code == 200
    assert resp.json() == [ROW]
    assert seen == {
        "from_": "2026-12-01",
        "to": "2026-12-05",
        "market": "cn",
        "limit": 500,
    }


async def test_review_read_requires_menu_review(client, viewer_header):
    resp = await client.get("/api/review/latest", headers=viewer_header)

    assert resp.status_code == 403


async def test_review_generate_without_pg_returns_503(
    client, user_header, monkeypatch
):
    monkeypatch.setattr(
        review_router.review_store, "is_available", lambda: False
    )
    monkeypatch.setattr(
        review_router.task_manager,
        "record",
        lambda *a, **k: pytest.fail("无 PG 不应进入生成"),
    )

    resp = await client.post(
        "/api/review/generate", json={"date": "2026-12-05"}, headers=user_header
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库不可用"


async def test_review_generate_runs_task_and_returns_review(
    client, user_header, monkeypatch
):
    generated = {
        "trade_date": "2026-12-05",
        "market": "cn",
        "markdown": "# 2026-12-05 大盘复盘",
        "llm_used": False,
        "pushed": True,
    }
    captured: dict = {}

    monkeypatch.setattr(
        review_router.review_store, "is_available", lambda: True
    )

    def fake_generate(trade_date=None, market="cn", use_llm=None):
        captured["generate"] = {
            "trade_date": trade_date,
            "market": market,
            "use_llm": use_llm,
        }
        return dict(generated)

    monkeypatch.setattr(review_router.service, "generate", fake_generate)

    def fake_record(kind, fn, params=None):
        captured["kind"] = kind
        captured["params"] = params
        captured["fn_result"] = fn(0)
        return {"id": 3, "kind": kind, "status": "succeeded"}

    monkeypatch.setattr(review_router.task_manager, "record", fake_record)

    resp = await client.post(
        "/api/review/generate",
        json={"date": "2026-12-05", "use_llm": False},
        headers=user_header,
    )

    assert resp.status_code == 200
    assert resp.json() == generated
    assert captured["kind"] == "market_review"
    assert captured["params"] == {"date": "2026-12-05", "use_llm": False}
    assert captured["generate"] == {
        "trade_date": "2026-12-05",
        "market": "cn",
        "use_llm": False,
    }
    assert captured["fn_result"] == generated


async def test_review_generate_invalid_date_returns_422(
    client, user_header, monkeypatch
):
    monkeypatch.setattr(
        review_router.review_store, "is_available", lambda: True
    )

    def fake_generate(trade_date=None, market="cn", use_llm=None):
        raise ValueError("日期格式非法")

    monkeypatch.setattr(review_router.service, "generate", fake_generate)
    monkeypatch.setattr(
        review_router.task_manager,
        "record",
        lambda kind, fn, params=None: fn(0),
    )

    resp = await client.post(
        "/api/review/generate", json={"date": "bad"}, headers=user_header
    )

    assert resp.status_code == 422


async def test_review_generate_requires_menu_review(client, viewer_header):
    resp = await client.post(
        "/api/review/generate", json={}, headers=viewer_header
    )

    assert resp.status_code == 403


async def test_review_generate_store_unavailable_returns_503(
    client, user_header, monkeypatch
):
    monkeypatch.setattr(
        review_router.review_store, "is_available", lambda: True
    )

    def fake_generate(trade_date=None, market="cn", use_llm=None):
        raise review_router.review_store.StoreUnavailable("复盘存储不可用")

    monkeypatch.setattr(review_router.service, "generate", fake_generate)
    monkeypatch.setattr(
        review_router.task_manager,
        "record",
        lambda kind, fn, params=None: fn(0),
    )

    resp = await client.post(
        "/api/review/generate", json={"date": "2026-12-05"}, headers=user_header
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库不可用"


async def test_review_generate_past_or_future_returns_422(
    client, user_header, monkeypatch
):
    monkeypatch.setattr(
        review_router.review_store, "is_available", lambda: True
    )

    def fake_generate(trade_date=None, market="cn", use_llm=None):
        raise ValueError("仅支持生成当日复盘")

    monkeypatch.setattr(review_router.service, "generate", fake_generate)
    monkeypatch.setattr(
        review_router.task_manager,
        "record",
        lambda kind, fn, params=None: fn(0),
    )

    for day in ("2026-12-05", "2999-01-01"):
        resp = await client.post(
            "/api/review/generate", json={"date": day}, headers=user_header
        )
        assert resp.status_code == 422
        assert resp.json()["detail"] == "仅支持生成当日复盘"
