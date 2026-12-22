# -*- coding: utf-8 -*-
"""单元测试：全级别 K 线加载完成后高分买点企微推送（含「介」整行加粗）与触发链路。"""

from __future__ import annotations

import asyncio
from datetime import datetime

from WebAPI import bsp_store, incremental_engine
from WebAPI.disclaimer import DISCLAIMER, assert_no_forbidden
from WebAPI.notify import notifier
from WebAPI.tasks import task_manager, task_store, watchdog as wd_mod
from WebAPI.wecom.pushers import eod_bsp_digest


def test_collect_eod_buy_signals_thresholds_dedup_and_pagination(monkeypatch) -> None:
    calls: list[dict] = []

    def _fake_query(**kwargs):
        calls.append(kwargs)
        kl = kwargs["kl_type"]
        page = kwargs["page"]
        if kl == "D" and page == 1:
            # 模拟 200 条满页触发第二页（实际只检查筛选与去重逻辑）
            return {
                "total": 201,
                "items": [
                    {
                        "code": "sz.000001",
                        "name": "平安银行",
                        "kl_type": "D",
                        "bsp_date": "2026-12-18",
                        "time_key": "2026-12-18 00:00:00",
                        "bsp_type": "1",
                        "is_buy": True,
                        "grade_score": 60,
                        "price": 10.5,
                        "is_sure": False,
                        "entry_point": False,
                    },
                    {
                        # 低于 60，防御性剔除
                        "code": "sz.000002",
                        "name": "万科A",
                        "kl_type": "D",
                        "bsp_date": "2026-12-18",
                        "time_key": "2026-12-18 00:00:00",
                        "bsp_type": "2",
                        "is_buy": True,
                        "grade_score": 59,
                    },
                    {
                        # 重复键保留更高分
                        "code": "sz.000001",
                        "name": "平安银行",
                        "kl_type": "D",
                        "bsp_date": "2026-12-18",
                        "time_key": "2026-12-18 00:00:00",
                        "bsp_type": "1",
                        "is_buy": True,
                        "grade_score": 72,
                        "price": 10.5,
                        "is_sure": False,
                        "entry_point": True,
                        "entry_method": "qjt",
                    },
                    {
                        # 卖点剔除
                        "code": "sh.600000",
                        "name": "浦发银行",
                        "kl_type": "D",
                        "bsp_date": "2026-12-18",
                        "time_key": "2026-12-18 00:00:00",
                        "bsp_type": "1",
                        "is_buy": False,
                        "grade_score": 90,
                    },
                ]
                + [
                    {
                        "code": f"sz.00{i:04d}",
                        "name": f"股{i}",
                        "kl_type": "D",
                        "bsp_date": "2026-12-18",
                        "time_key": "2026-12-18 00:00:00",
                        "bsp_type": "2",
                        "is_buy": True,
                        "grade_score": 60,
                    }
                    for i in range(10, 206)
                ],
            }
        if kl == "D" and page == 2:
            return {
                "total": 201,
                "items": [
                    {
                        "code": "sh.600519",
                        "name": "贵州茅台",
                        "kl_type": "D",
                        "bsp_date": "2026-12-18",
                        "time_key": "2026-12-18 00:00:00",
                        "bsp_type": "3a",
                        "is_buy": True,
                        "grade_score": 88,
                    }
                ],
            }
        if kl == "60m":
            return {
                "total": 2,
                "items": [
                    {
                        "code": "sh.600117",
                        "name": "西宁特钢",
                        "kl_type": "60m",
                        "bsp_date": "2026-12-18",
                        "time_key": "2026-12-18 10:30:00",
                        "bsp_type": "1",
                        "is_buy": True,
                        "grade_score": 65,  # >65，应被排除
                    },
                    {
                        "code": "sh.600118",
                        "name": "中国卫星",
                        "kl_type": "60m",
                        "bsp_date": "2026-12-18",
                        "time_key": "2026-12-18 14:00:00",
                        "bsp_type": "1",
                        "is_buy": True,
                        "grade_score": 66,  # >65，应保留
                    },
                ],
            }
        return {"total": 0, "items": []}

    monkeypatch.setattr(bsp_store, "query_bsp", _fake_query)
    grouped = eod_bsp_digest.collect_eod_buy_signals("2026-12-18")

    # 只查目标 5 级别，不查 15m/5m
    queried_levels = {c["kl_type"]: c["grade_score_min"] for c in calls}
    assert queried_levels == {"M": 60, "W": 60, "D": 60, "60m": 66, "30m": 66}
    assert all(c["is_buy"] is True for c in calls)
    assert all(c["date_from"] == "2026-12-18" and c["date_to"] == "2026-12-18" for c in calls)

    # D 级含分页第二页、含「介」的平安银行排在最前且保留高分 72
    d_codes = [r["code"] for r in grouped["D"]]
    assert d_codes[0] == "sz.000001"
    assert grouped["D"][0]["grade_score"] == 72
    assert "sh.600519" in d_codes
    assert "sz.000002" not in d_codes
    assert "sh.600000" not in d_codes

    # 60m 排除 65、保留 66
    assert [r["code"] for r in grouped["60m"]] == ["sh.600118"]


def test_render_eod_buy_digest_bold_entry_and_disclaimer() -> None:
    grouped = {
        "M": [],
        "W": [],
        "D": [
            {
                "code": "sz.000001",
                "name": "平安银行",
                "bsp_type": "1",
                "grade_score": 79,
                "price": 10.25,
                "is_sure": False,
                "entry_point": True,
                "entry_method": "qjt",
            },
            {
                "code": "sz.000002",
                "name": "万科A",
                "bsp_type": "2",
                "grade_score": 70,
                "price": 8.3,
                "is_sure": True,
                "entry_point": False,
            },
        ],
        "60m": [
            {
                "code": "sh.600512",
                "name": "腾达建设",
                "bsp_type": "1p",
                "grade_score": 72,
                "price": 1.63,
                "time_key": "2026-12-18 11:30:00",
                "is_sure": False,
                "entry_point": True,
                "entry_method": "aux",
            }
        ],
        "30m": [],
    }
    chunks = eod_bsp_digest.render_eod_buy_digest("2026-12-18", grouped)
    assert len(chunks) == 1
    body = chunks[0]["body"]
    assert_no_forbidden(chunks[0]["title"] + "\n" + body)
    assert DISCLAIMER in body
    assert "含 **介 2 条**" in body

    lines = body.splitlines()
    entry_d = [ln for ln in lines if "sz.000001" in ln][0]
    plain_d = [ln for ln in lines if "sz.000002" in ln][0]
    entry_60 = [ln for ln in lines if "sh.600512" in ln][0]

    assert entry_d.startswith("**") and entry_d.endswith("**")
    assert "·介(区间套)" in entry_d
    assert not plain_d.startswith("**")
    assert entry_60.startswith("**") and entry_60.endswith("**")
    assert "·介(辅助确认)" in entry_60
    assert "11:30" in entry_60


def test_render_eod_buy_digest_chunks_respect_byte_limit() -> None:
    rows = [
        {
            "code": f"sh.60{i:04d}",
            "name": f"测试股份{i:02d}",
            "bsp_type": "1",
            "grade_score": 70 + (i % 10),
            "price": 12.34,
            "time_key": "2026-12-18 14:30:00",
            "is_sure": False,
            "entry_point": i % 5 == 0,
            "entry_method": "qjt" if i % 5 == 0 else None,
        }
        for i in range(65)
    ]
    grouped = {"M": [], "W": [], "D": [], "60m": [], "30m": rows}
    chunks = eod_bsp_digest.render_eod_buy_digest(
        "2026-12-18", grouped, max_chunk_bytes=1200
    )
    assert len(chunks) > 1
    combined = "\n".join(c["body"] for c in chunks)
    for r in rows:
        assert r["code"] in combined
    for c in chunks:
        assert len(f"{c['title']}\n\n{c['body']}".encode("utf-8")) <= 1200
    assert "1/" in chunks[0]["title"]
    assert DISCLAIMER in chunks[-1]["body"]


def test_push_eod_buy_digest_delivery_states(monkeypatch) -> None:
    monkeypatch.setattr(eod_bsp_digest, "EOD_BSP_PUSH_ENABLED", True)
    monkeypatch.setenv("WECOM_ENABLED", "1")

    # 空信号
    monkeypatch.setattr(
        eod_bsp_digest,
        "collect_eod_buy_signals",
        lambda d: {k: [] for k in eod_bsp_digest.TARGET_PERIODS},
    )
    res_empty = eod_bsp_digest.push_eod_buy_digest("2026-12-18")
    assert res_empty["note"] == "no_signals"
    assert res_empty["delivered"] is True
    assert res_empty["sent"] is False

    # 非空：成功投递
    monkeypatch.setattr(
        eod_bsp_digest,
        "collect_eod_buy_signals",
        lambda d: {
            "M": [],
            "W": [],
            "D": [{"code": "sz.000001", "name": "平安银行", "bsp_type": "1", "grade_score": 70}],
            "60m": [],
            "30m": [],
        },
    )
    captured_msgs: list = []

    def _ok_notify(msg):
        captured_msgs.append(msg)
        return [{"channel": "wecom_bot", "status": "ok"}]

    monkeypatch.setattr(notifier, "notify", _ok_notify)
    res_ok = eod_bsp_digest.push_eod_buy_digest("2026-12-18")
    assert res_ok["delivered"] is True
    assert res_ok["sent"] is True
    assert captured_msgs[0].event_type == "alert.triggered"
    assert captured_msgs[0].context["format"] == "markdown"

    # 非空：企微未送达 → delivered=False
    monkeypatch.setattr(
        notifier,
        "notify",
        lambda msg: [{"channel": "wecom_bot", "status": "skipped", "error": "unbound"}],
    )
    res_fail = eod_bsp_digest.push_eod_buy_digest("2026-12-18")
    assert res_fail["delivered"] is False
    assert res_fail["sent"] is False


def test_watchdog_bsp_eod_push_flow(monkeypatch) -> None:
    wd = wd_mod.TaskWatchdog()
    events: list[str] = []
    succeeded: set[tuple[str, str]] = set()
    active_kinds: set[str] = set()

    monkeypatch.setattr(eod_bsp_digest, "EOD_BSP_PUSH_ENABLED", True)
    monkeypatch.setattr(
        wd_mod,
        "has_succeeded_for_date",
        lambda kind, d: (kind, d) in succeeded,
    )
    monkeypatch.setattr(wd_mod, "_has_active_run", lambda kind: kind in active_kinds)
    monkeypatch.setattr(
        task_store,
        "list_runs",
        lambda kind, status, limit: [],
    )
    monkeypatch.setattr(
        incremental_engine,
        "list_stale_keys",
        lambda periods=None, day=None: [("sz.000001", "D", "QFQ")],
    )
    monkeypatch.setattr(
        incremental_engine,
        "catch_up",
        lambda periods=None, day=None: events.append(f"catch_up:{','.join(periods)}:{day}") or {"updated": 1},
    )
    monkeypatch.setattr(
        eod_bsp_digest,
        "push_eod_buy_digest",
        lambda day, force=False, trigger="eod": events.append(f"push:{day}:{trigger}") or {"delivered": True, "sent": True},
    )

    def _fake_record(kind, fn, params=None):
        res = fn(1)
        succeeded.add((kind, params["target_date"]))
        return {"id": 1, "kind": kind, "status": "succeeded", "progress": res}

    monkeypatch.setattr(task_manager, "record", _fake_record)

    now = datetime(2026, 12, 21, 21, 40, 0)
    # 1) 全级别 K 线未完成 → 等待
    r1 = asyncio.run(wd._patrol_bsp_eod_push(now))
    assert r1["status"] == "waiting_all_klines"
    assert events == []

    # 2) 全级别 K 线完成但 bsp_eod 运行中 → 等待 bsp_eod
    succeeded.add(("kl_ingest_eod_rest", "2026-12-21"))
    active_kinds.add("bsp_eod")
    r2 = asyncio.run(wd._patrol_bsp_eod_push(now))
    assert r2["status"] == "waiting_bsp_eod"
    assert events == []

    # 3) bsp_eod 空闲 → 先补算目标 5 级别再推送
    active_kinds.clear()
    r3 = asyncio.run(wd._patrol_bsp_eod_push(now))
    assert r3["status"] == "triggered"
    assert events == [
        "catch_up:M,W,D,60m,30m:2026-12-21",
        "push:2026-12-21:watchdog",
    ]

    # 4) 同日再次巡检 → 幂等跳过
    r4 = asyncio.run(wd._patrol_bsp_eod_push(now))
    assert r4["status"] == "already_done"
    assert len(events) == 2


def test_run_bsp_eod_triggers_push_when_all_kl_done(monkeypatch) -> None:
    triggered: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(eod_bsp_digest, "EOD_BSP_PUSH_ENABLED", True)
    monkeypatch.setattr(
        incremental_engine,
        "run_eod_pipeline",
        lambda day=None: {"scanned": 1, "updated": 1, "failed": []},
    )
    monkeypatch.setattr(incremental_engine, "mark_eod_ok", lambda: None)
    monkeypatch.setattr(
        task_manager,
        "record",
        lambda kind, fn, params=None: (fn(1), {"id": 1, "kind": kind, "status": "succeeded"})[1],
    )
    monkeypatch.setattr(
        wd_mod,
        "has_succeeded_for_date",
        lambda kind, d: kind == "kl_ingest_eod_rest" and d == "2026-12-21",
    )
    monkeypatch.setattr(
        wd_mod,
        "run_bsp_eod_push",
        lambda d, trigger="watchdog", ensure_bsp=True: triggered.append((d, trigger, ensure_bsp)),
    )

    wd_mod.run_bsp_eod("2026-12-21", trigger="schedule")
    assert triggered == [("2026-12-21", "bsp_eod", False)]
