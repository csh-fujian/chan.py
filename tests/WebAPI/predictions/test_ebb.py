# -*- coding: utf-8 -*-
"""主线退潮判定（Phase 4 Task 4.2）单元测试。

显式构造 ``sector_daily`` / ``limit_pool_daily`` 的多日序列，不触网、不连 PG。
"""

from __future__ import annotations

import WebAPI.predictions.ebb as ebb

DAYS = ["2026-12-09", "2026-12-10", "2026-12-11"]
DATE = DAYS[-1]


def _row(
    day: str,
    code: str,
    *,
    sector_type: str = "concept",
    name: str | None = None,
    net: float | None = 1.0,
    change: float | None = 1.0,
) -> dict:
    return {
        "trade_date": day,
        "sector_type": sector_type,
        "sector_code": code,
        "sector_name": name or code,
        "net_inflow": net,
        "change_pct": change,
    }


def _pool(
    day: str,
    code: str,
    *,
    pool: str = "limit_up",
    industry: str | None = None,
    seal_ratio: float | None = None,
) -> dict:
    return {
        "trade_date": day,
        "code": code,
        "pool": pool,
        "industry": industry,
        "seal_ratio": seal_ratio,
    }


def _event(code: str = "BK1", event_id: int = 7) -> dict:
    return {
        "id": event_id,
        "target_key": code,
        "verdict": "主线",
        "dedup_key": f"sector_mainline:sector:{code}:{DATE}",
        "status": "active",
    }


def _rows_by_day(changes: list[float], nets: list[float], code: str = "BK1"):
    return {
        day: [_row(day, code, net=net, change=change)]
        for day, change, net in zip(DAYS, changes, nets)
    }


def _compute(rows_by_day, pool_by_day=None, events=None, **kwargs):
    return ebb._compute(
        DATE,
        events if events is not None else [_event()],
        rows_by_day,
        pool_by_day or {},
        **kwargs,
    )


# ---------------------------------------------------------------- 范围
def test_ebb_only_for_mainline_sectors():
    rows = {
        day: [
            _row(day, "BK1", net=1, change=1),
            _row(day, "BK2", net=-1, change=-1),
        ]
        for day in DAYS
    }

    out = _compute(rows)

    assert [row["target_key"] for row in out] == ["BK1"]


# ---------------------------------------------------------------- 四信号
def test_capital_outflow_signal():
    out = _compute(_rows_by_day([1, 2, 3], [5, 6, -1]))

    signals = out[0]["axes_json"]["signals"]
    assert signals["capital_outflow"] is True
    assert out[0]["verdict"] == ebb.VERDICT_EBB


def test_rank_decay_signal():
    """板块涨幅排名连续两日下滑 → gain_decay。"""
    changes = {
        "BK1": [5, 2, -1],
        "BK2": [1, 3, 4],
        "BK3": [0, 0, 5],
    }
    rows = {
        day: [
            _row(day, code, net=1, change=values[index])
            for code, values in changes.items()
        ]
        for index, day in enumerate(DAYS)
    }

    out = ebb._compute(DATE, [_event("BK1")], rows, {})

    assert out[0]["axes_json"]["signals"]["gain_decay"] is True


def test_divergence_widening_signal():
    rows = {
        day: [
            _row(
                day,
                "BK0475",
                sector_type="csrc_industry",
                name="银行",
                net=1,
                change=1,
            )
        ]
        for day in DAYS
    }
    pool = {
        DAYS[-2]: [_pool(DAYS[-2], "sh.600000", industry="银行", seal_ratio=60.0)],
        DATE: [
            _pool(DATE, "sh.600000", industry="银行", seal_ratio=40.0),
            _pool(DATE, "sh.600001", industry="银行", pool="broken"),
        ],
    }

    out = ebb._compute(
        DATE, [_event("BK0475")], rows, pool
    )

    assert out[0]["axes_json"]["signals"]["divergence_widening"] is True


def test_structure_break_signal_when_available():
    rows = _rows_by_day([1, 2, 3], [5, 6, 7])

    out = _compute(
        rows,
        structure_rows={
            "BK1": {
                "has_bsp": True,
                "bsp_is_buy": False,
                "price": 8.0,
                "last_zs_low": 9.0,
            }
        },
    )

    axes_json = out[0]["axes_json"]
    assert axes_json["signals"]["structure_break"] is True
    assert axes_json["structure_missing"] is False


def test_missing_structure_caps_confidence():
    pool = {
        DAYS[-2]: [_pool(DAYS[-2], "sh.600000", industry="银行", seal_ratio=60.0)],
        DATE: [
            _pool(DATE, "sh.600000", industry="银行", seal_ratio=40.0),
            _pool(DATE, "sh.600001", industry="银行", pool="broken"),
        ],
    }
    # 让 divergence 能匹配：板块改成 csrc_industry/银行；资金、涨幅、分歧三信号全中。
    rows = {
        day: [_row(day, "BK1", sector_type="csrc_industry", name="银行",
                   net=net, change=change)]
        for day, change, net in zip(DAYS, [5, -1, -2], [5, 6, -1])
    }

    out = _compute(rows, pool)

    axes_json = out[0]["axes_json"]
    assert axes_json["structure_missing"] is True
    assert axes_json["score_capped"] is True
    assert out[0]["score"] == ebb.EBB_STRUCTURE_MISSING_CAP
    assert out[0]["score"] <= 70


def test_insufficient_history_yields_no_ebb():
    """四信号全部无法评估（只有 1 天序列）→ 不写状态行。

    不能在零证据下输出「上涨中继」——那等于把「无法判断」当成「健康」。
    """
    rows = {DATE: [_row(DATE, "BK1", net=10, change=1)]}

    out = _compute(rows)

    assert out == []


def test_zero_available_signals_writes_nothing_even_when_healthy():
    """当日资金/涨幅同向也不能替代信号：没有可评估信号就不写行。"""
    rows = {DATE: [_row(DATE, "BK1", net=10, change=5)]}

    out = _compute(rows, structure_rows={}, pool_by_day={})

    assert out == []


def test_no_hits_score_is_none():
    """未命中任何信号时 score/qual 必须为 None（score 只表示退潮信号强度）。"""
    rows = _rows_by_day([1, 2, 3], [5, 6, 7])
    structure = {"BK1": {"has_bsp": False, "price": 10.0, "last_zs_low": 9.0}}

    out = _compute(rows, structure_rows=structure)

    assert out[0]["verdict"] == ebb.VERDICT_RELAY
    assert out[0]["axes_json"]["hits"] == []
    assert out[0]["score"] is None
    assert out[0]["qual"] is None


# ---------------------------------------------------------------- 证据/强度
def test_evidence_links_upstream_mainline():
    out = _compute(_rows_by_day([1, 2, 3], [5, 6, 7]), events=[_event("BK1", 42)])

    upstream = out[0]["evidence_json"]["upstream_mainline"]
    assert upstream["id"] == 42
    assert upstream["dedup_key"] == "sector_mainline:sector:BK1:2026-12-11"
    assert out[0]["evidence_json"]["upstream_divergence"] is None


def test_handoff_sector_is_judged_with_divergence_upstream():
    """4.3 的「分歧转退潮」转交本模块：非主线板块也要判退潮，证据链指回分歧事件。"""
    event = {
        "id": 77,
        "target_key": "BK1",
        "verdict": "分歧转退潮",
        "dedup_key": "sector_divergence:sector:BK1:2026-12-11",
        "status": "active",
        "_source": ebb.SOURCE_HANDOFF,
    }

    out = _compute(_rows_by_day([1, 2, 3], [5, 6, 7]), events=[event])

    assert [row["target_key"] for row in out] == ["BK1"]
    evidence = out[0]["evidence_json"]
    assert evidence["upstream_mainline"] is None
    assert evidence["upstream_divergence"]["id"] == 77
    assert (
        evidence["upstream_divergence"]["dedup_key"]
        == "sector_divergence:sector:BK1:2026-12-11"
    )
    assert out[0]["axes_json"]["upstream_source"] == ebb.SOURCE_HANDOFF


def test_load_inputs_merges_handoff_and_prefers_mainline(monkeypatch):
    """上游 = 当日主线 ∪ 当日分歧转退潮；同一板块以主线为准（去重键相同）。"""
    pages = {
        "sector_mainline": [
            {"id": 1, "target_key": "BK1", "verdict": "主线", "status": "active"},
        ],
        "sector_divergence": [
            {"id": 2, "target_key": "BK1", "verdict": "分歧转退潮", "status": "active"},
            {"id": 3, "target_key": "BK2", "verdict": "分歧转退潮", "status": "active"},
            {"id": 4, "target_key": "BK3", "verdict": "分歧转退潮", "status": "invalidated"},
        ],
    }

    def fake_list(kind="", **kwargs):
        return {"items": pages.get(kind, [])}

    monkeypatch.setattr(ebb.prediction_store, "list_events", fake_list)
    monkeypatch.setattr(
        ebb.kl_reader,
        "sector_daily_range",
        lambda start, end: [
            _row(DATE, "BK1"), _row(DATE, "BK2"), _row(DATE, "BK3"),
        ],
    )
    monkeypatch.setattr(ebb.kl_reader, "limit_pool_daily_series", lambda s, e: [])
    monkeypatch.setattr(ebb, "load_structure_rows", lambda day, codes: {})

    loaded = ebb._load_inputs(DATE)

    events = {item["target_key"]: item for item in loaded["mainline_events"]}
    assert set(events) == {"BK1", "BK2"}  # BK3 已 invalidated，不参与
    assert events["BK1"]["_source"] == ebb.SOURCE_MAINLINE  # 冲突时主线优先
    assert events["BK2"]["_source"] == ebb.SOURCE_HANDOFF


def test_multiple_signals_increase_score():
    structure = {
        "BK1": {"has_bsp": False, "price": 10.0, "last_zs_low": 9.0}
    }
    rows_one = _rows_by_day([1, 2, 3], [5, 6, -1])
    pool_flat = {
        DAYS[-2]: [
            _pool(DAYS[-2], "sh.600000", industry="BK1", seal_ratio=50.0),
            _pool(DAYS[-2], "sh.600001", industry="BK1", pool="broken"),
        ],
        DATE: [
            _pool(DATE, "sh.600000", industry="BK1", seal_ratio=50.0),
            _pool(DATE, "sh.600001", industry="BK1", pool="broken"),
        ],
    }
    # 用 csrc_industry 名称匹配 hy，避免 memberships。
    rows_one = {
        day: [
            _row(day, "BK1", sector_type="csrc_industry", name="BK1",
                 net=net, change=change)
        ]
        for day, change, net in zip(DAYS, [1, 2, 3], [5, 6, -1])
    }
    one = _compute(rows_one, pool_flat, structure_rows=structure)[0]

    pool_widen = {
        DAYS[-2]: [_pool(DAYS[-2], "sh.600000", industry="BK1", seal_ratio=60.0)],
        DATE: [
            _pool(DATE, "sh.600000", industry="BK1", seal_ratio=40.0),
            _pool(DATE, "sh.600001", industry="BK1", pool="broken"),
        ],
    }
    two = _compute(rows_one, pool_widen, structure_rows=structure)[0]

    assert two["score"] > one["score"]
    assert len(two["axes_json"]["hits"]) > len(one["axes_json"]["hits"])
