# -*- coding: utf-8 -*-
"""买卖点列表新增筛选（证据强度/买卖点时间/涨跌幅）与多条件组合排序测试。"""

from __future__ import annotations

import asyncio
import os
from datetime import date

import exchange_calendars as xcals
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ChanAnalyse.DataAPI import IngestUtil
from ChanAnalyse.DataAPI.trade_calendar import MairuiCalendar
from WebAPI import bsp_store
from WebAPI.routers import bsp as bsp_router


def test_parse_bsp_sort_valid_dedupe_and_invalid():
    assert bsp_store.parse_bsp_sort("") == []
    assert bsp_store.parse_bsp_sort("grade_score:desc,change_pct:asc,bsp_time") == [
        ("grade_score", "desc"),
        ("change_pct", "asc"),
        ("bsp_time", "desc"),
    ]
    # code 省略方向默认 asc，重复字段保留最高优先级（首次出现）
    assert bsp_store.parse_bsp_sort("code,grade_score:asc,code:desc") == [
        ("code", "asc"),
        ("grade_score", "asc"),
    ]
    with pytest.raises(ValueError, match="不支持的排序字段"):
        bsp_store.parse_bsp_sort("bad_field:desc")
    with pytest.raises(ValueError, match="不支持的排序方向"):
        bsp_store.parse_bsp_sort("grade_score:sideways")


def test_normalize_time_param():
    assert bsp_router._normalize_time_param("", "time_from", is_end=False) == ""
    assert bsp_router._normalize_time_param("2026-12-18", "time_from", is_end=False) == "2026-12-18 00:00:00"
    assert bsp_router._normalize_time_param("2026-12-18", "time_to", is_end=True) == "2026-12-18 23:59:59"
    assert bsp_router._normalize_time_param("2026-12-18 10:30", "time_from", is_end=False) == "2026-12-18 10:30:00"
    assert bsp_router._normalize_time_param("2026-12-18 10:30", "time_to", is_end=True) == "2026-12-18 10:30:59"
    assert bsp_router._normalize_time_param("2026-12-18 14:30:00", "time_to", is_end=True) == "2026-12-18 14:30:00"
    with pytest.raises(HTTPException) as exc_info:
        bsp_router._normalize_time_param("2026/12/18", "time_from", is_end=False)
    assert exc_info.value.status_code == 422


def test_bsp_list_param_validation():
    with pytest.raises(HTTPException) as e1:
        asyncio.run(bsp_router.bsp_list(grade_qual="很强,无效档位"))
    assert e1.value.status_code == 400

    with pytest.raises(HTTPException) as e2:
        asyncio.run(bsp_router.bsp_list(grade_score_min=80, grade_score_max=60))
    assert e2.value.status_code == 422

    with pytest.raises(HTTPException) as e3:
        asyncio.run(bsp_router.bsp_list(grade_score_max=101))
    assert e3.value.status_code == 422

    with pytest.raises(HTTPException) as e4:
        asyncio.run(bsp_router.bsp_list(change_pct_min=5.0, change_pct_max=2.0))
    assert e4.value.status_code == 422

    with pytest.raises(HTTPException) as e5:
        asyncio.run(bsp_router.bsp_list(sort="nonexistent:desc"))
    assert e5.value.status_code == 400

    with pytest.raises(HTTPException) as e6:
        asyncio.run(bsp_router.bsp_list(time_from="2026-12-18 15:00:00", time_to="2026-12-18 10:00:00"))
    assert e6.value.status_code == 422


@pytest.mark.skipif(not os.environ.get("PG_DSN"), reason="PG_DSN not configured")
def test_bsp_live_pg_duckdb_filters_and_multi_sort():
    # 1) 证据强度多选 + 分数区间 + 买卖点时间 + 涨跌幅 + 多字段组合排序
    res = bsp_store.query_bsp(
        date_from="2026-12-16",
        date_to="2026-12-18",
        time_from="2026-12-16 09:30:00",
        time_to="2026-12-18 15:00:00",
        grade_quals=["较强", "很强"],
        grade_score_min=60,
        grade_score_max=90,
        change_pct_min=2.0,
        sort_specs=[("grade_score", "desc"), ("change_pct", "desc"), ("bsp_time", "desc")],
        page=1,
        page_size=20,
    )
    items = res["items"]
    assert res["total"] >= len(items)
    if items:
        for it in items:
            assert it["grade_qual"] in ("较强", "很强")
            assert 60 <= it["grade_score"] <= 90
            assert "2026-12-16 09:30:00" <= it["time_key"] <= "2026-12-18 15:00:00"
            assert it["change_pct"] >= 2.0
        keys = [(-it["grade_score"], -it["change_pct"], it["time_key"]) for it in items]
        for prev, curr in zip(keys, keys[1:]):
            assert (prev[0], prev[1]) <= (curr[0], curr[1])
            if (prev[0], prev[1]) == (curr[0], curr[1]):
                assert prev[2] >= curr[2]

    # 2) 涨跌幅升序 + 强度分降序组合排序
    res2 = bsp_store.query_bsp(
        date_from="2026-12-16",
        date_to="2026-12-18",
        change_pct_max=-1.0,
        sort_specs=[("change_pct", "asc"), ("grade_score", "desc")],
        page=1,
        page_size=20,
    )
    items2 = res2["items"]
    if items2:
        assert all(it["change_pct"] <= -1.0 for it in items2)
        for prev, curr in zip(items2, items2[1:]):
            assert prev["change_pct"] <= curr["change_pct"]
            if prev["change_pct"] == curr["change_pct"]:
                ps = prev["grade_score"] if prev["grade_score"] is not None else -1
                cs = curr["grade_score"] if curr["grade_score"] is not None else -1
                assert ps >= cs


def test_get_recent_trading_days_with_xshg_calendar():
    cal = xcals.get_calendar("XSHG")
    # 周日 → 上周四、周五
    r_sun = bsp_store.get_recent_trading_days(2, as_of=date(2026, 12, 20), calendar=cal)
    assert r_sun["days"] == ["2026-12-17", "2026-12-18"]
    assert r_sun["date_from"] == "2026-12-17"
    assert r_sun["date_to"] == "2026-12-18"
    assert r_sun["time_from"] == "2026-12-17 00:00:00"
    assert r_sun["time_to"] == "2026-12-18 23:59:59"
    assert r_sun["source"] == "exchange_calendars"

    # 交易日周一 → 上周五、本周一
    r_mon = bsp_store.get_recent_trading_days(2, as_of=date(2026, 12, 21), calendar=cal)
    assert r_mon["days"] == ["2026-12-18", "2026-12-21"]

    # 国庆假期 → 节前最后两个交易日
    r_hol = bsp_store.get_recent_trading_days(2, as_of=date(2026, 10, 3), calendar=cal)
    assert r_hol["days"] == ["2026-09-29", "2026-09-30"]

    # 节后首个交易日 → 节前最后一日 + 节后首日
    r_post = bsp_store.get_recent_trading_days(2, as_of=date(2026, 10, 8), calendar=cal)
    assert r_post["days"] == ["2026-09-30", "2026-10-08"]


def test_get_recent_trading_days_with_mairui_calendar():
    cal = MairuiCalendar(["2026-12-16", "2026-12-17", "2026-12-18"])
    res = bsp_store.get_recent_trading_days(2, as_of=date(2026, 12, 18), calendar=cal)
    assert res["days"] == ["2026-12-17", "2026-12-18"]
    assert res["source"] == "trade_calendar"


def test_get_recent_trading_days_fallback_out_of_bounds_and_unavailable(monkeypatch):
    # 日历覆盖上限早于 as_of → 回退工作日（跳过周末）
    cal = MairuiCalendar(["2026-12-16", "2026-12-17"])
    res_oob = bsp_store.get_recent_trading_days(2, as_of=date(2026, 12, 20), calendar=cal)
    assert res_oob["source"] == "weekday_fallback"
    assert res_oob["days"] == ["2026-12-17", "2026-12-18"]

    # 日历不可用 → 回退工作日（跳过周末）
    monkeypatch.setattr(IngestUtil, "get_calendar", lambda: None)
    res_none = bsp_store.get_recent_trading_days(2, as_of=date(2026, 12, 20))
    assert res_none["source"] == "weekday_fallback"
    assert res_none["days"] == ["2026-12-17", "2026-12-18"]


def test_bsp_trading_days_endpoint():
    app = FastAPI()
    app.include_router(bsp_router.router)
    client = TestClient(app)

    resp = client.get("/api/bsp/trading-days")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["days"]) == 2
    assert body["date_from"] == body["days"][0]
    assert body["date_to"] == body["days"][-1]
    assert body["time_from"] == f"{body['date_from']} 00:00:00"
    assert body["time_to"] == f"{body['date_to']} 23:59:59"

    resp3 = client.get("/api/bsp/trading-days?days=3")
    assert resp3.status_code == 200
    assert len(resp3.json()["days"]) == 3

    assert client.get("/api/bsp/trading-days?days=0").status_code == 422
    assert client.get("/api/bsp/trading-days?days=31").status_code == 422
