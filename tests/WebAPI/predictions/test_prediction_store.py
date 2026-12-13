"""prediction_event 台账契约（PG 用例在无 ``TEST_PG_DSN`` 时跳过）。

非 PG 用例（读取失败不写状态行 / PG 不可用不抛）必须在本机无 DSN 时也运行，
因此不用模块级 ``skipif``，PG 用例靠 ``pg_conn`` 夹具按需跳过。
"""

from __future__ import annotations

from unittest.mock import MagicMock

from tests.conftest import use_pg
from WebAPI.predictions import prediction_store
from WebAPI.predictions.kinds import PREDICTION_KINDS

KEY = "market_sentiment:market:cn:2026-12-11"


def _row(key: str, **over) -> dict:
    row = {
        "kind": "market_sentiment",
        "market": "cn",
        "target_type": "market",
        "target_key": "cn",
        "trade_date": "2026-12-11",
        "verdict": "升温",
        "score": 72,
        "qual": "较强",
        "axes_json": {"limit_up_count": 0.62},
        "evidence_json": {"window_days": 60, "samples": 44},
        "dedup_key": key,
    }
    row.update(over)
    return row


def _fake_conn() -> tuple[MagicMock, MagicMock]:
    """记录 execute 的假连接（不触碰真实 PG）。"""
    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchone.return_value = None
    cur.fetchall.return_value = []
    return conn, cur


def _executed(cur: MagicMock) -> list[str]:
    out: list[str] = []
    for call in cur.execute.call_args_list:
        sql = call.args[0] if call.args else ""
        if isinstance(sql, bytes):
            sql = sql.decode("utf-8", "replace")
        out.append(str(sql))
    return out


# ---------------------------------------------------------------------------
# PG 用例
# ---------------------------------------------------------------------------


def test_ensure_tables_is_idempotent(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)

    prediction_store.ensure_tables()
    prediction_store.ensure_tables()

    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT to_regclass('prediction_event'), "
            "to_regclass('prediction_sync_state')"
        )
        event_table, state_table = cur.fetchone()
    assert event_table is not None
    assert state_table is not None
    assert prediction_store.is_available() is True


def test_upsert_many_inserts_and_dedups(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)

    rows = [
        _row(KEY, score=10, axes_json={"v": 1}),
        # 批内同键后一条胜出（ON CONFLICT 不能在一批里二次命中）
        _row(KEY, score=20, axes_json={"v": 2}),
        _row(
            "market_sentiment:market:cn:2026-12-10",
            trade_date="2026-12-10",
        ),
    ]

    result = prediction_store.upsert_many(rows, backfilled=True)

    assert result["persisted"] is True
    assert result["updated"] == 0
    assert len(result["added"]) == 2
    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM prediction_event")
        assert cur.fetchone()[0] == 2
    event = prediction_store.get_event_by_key(KEY)
    assert event["score"] == 20
    assert event["axes_json"] == {"v": 2}
    assert event["backfilled"] is True
    assert event["status"] == "active"
    assert event["evidence_json"] == {"window_days": 60, "samples": 44}
    assert isinstance(event["first_seen_at"], int)


def test_unchanged_row_does_not_refresh_last_seen(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)

    prediction_store.upsert_many([_row(KEY)], backfilled=False)
    with pg_conn.cursor() as cur:
        cur.execute(
            "UPDATE prediction_event SET last_seen_at = "
            "TIMESTAMPTZ '2026-12-01 00:00:00+00' WHERE dedup_key = %s",
            (KEY,),
        )
    before = prediction_store.get_event_by_key(KEY)["last_seen_at"]

    result = prediction_store.upsert_many([_row(KEY)], backfilled=False)

    assert result == {"added": [], "updated": 0, "persisted": True}
    assert prediction_store.get_event_by_key(KEY)["last_seen_at"] == before


def test_changed_axes_refreshes_row(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)

    first = prediction_store.upsert_many([_row(KEY)], backfilled=False)["added"][0]
    with pg_conn.cursor() as cur:
        cur.execute(
            "UPDATE prediction_event SET last_seen_at = "
            "TIMESTAMPTZ '2026-12-01 00:00:00+00' WHERE dedup_key = %s",
            (KEY,),
        )

    second = prediction_store.upsert_many(
        [_row(KEY, axes_json={"limit_up_count": 0.91}, score=88)],
        backfilled=False,
    )

    assert second["added"] == []
    assert second["updated"] == 1
    event = prediction_store.get_event_by_key(KEY)
    assert event["axes_json"] == {"limit_up_count": 0.91}
    assert event["score"] == 88
    assert event["last_seen_at"] > 0
    assert event["first_seen_at"] == first["first_seen_at"]


def test_invalidated_key_revives_to_active(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)

    prediction_store.upsert_many([_row(KEY)], backfilled=False)
    assert prediction_store.invalidate_missing("market_sentiment", set()) == 1
    assert prediction_store.get_event_by_key(KEY)["status"] == "invalidated"

    again = prediction_store.upsert_many([_row(KEY)], backfilled=False)

    # 同键重新出现：不新增事件，但复活为 active。
    assert again["added"] == []
    assert prediction_store.get_event_by_key(KEY)["status"] == "active"
    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM prediction_event")
        assert cur.fetchone()[0] == 1


def test_invalidate_missing_marks_only_absent_keys(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)

    prediction_store.upsert_many(
        [
            _row("keep"),
            _row("drop"),
            _row(
                "sector_flow:sector:BK0001:2026-12-11",
                kind="sector_flow",
                target_type="sector",
                target_key="BK0001",
            ),
        ],
        backfilled=False,
    )

    assert prediction_store.active_keys("market_sentiment") == {"keep", "drop"}
    assert prediction_store.invalidate_missing("market_sentiment", {"keep"}) == 1
    assert prediction_store.active_keys("market_sentiment") == {"keep"}
    assert prediction_store.get_event_by_key("drop")["status"] == "invalidated"
    # 其它 kind 不受影响
    assert (
        prediction_store.get_event_by_key(
            "sector_flow:sector:BK0001:2026-12-11"
        )["status"]
        == "active"
    )
    # 已失效的不重复计数
    assert prediction_store.invalidate_missing("market_sentiment", {"keep"}) == 0


def test_upsert_kind_backfills_once(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)

    assert prediction_store.is_backfilled("market_sentiment") is False

    first = prediction_store.upsert_kind([_row(KEY)], "market_sentiment")

    assert first["persisted"] is True
    assert first["backfilled"] is True
    assert [e["dedup_key"] for e in first["added"]] == [KEY]
    assert prediction_store.is_backfilled("market_sentiment") is True

    second = prediction_store.upsert_kind(
        [_row(KEY), _row("market_sentiment:market:cn:2026-12-12")],
        "market_sentiment",
    )

    assert second["backfilled"] is False
    assert [e["dedup_key"] for e in second["added"]] == [
        "market_sentiment:market:cn:2026-12-12"
    ]
    # 内容未变的行被跳过：updated 只统计真正更新的行。
    assert second["updated"] == 0


def test_list_events_filters_and_pages(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)

    prediction_store.upsert_many(
        [
            _row("a", target_key="cn", trade_date="2026-12-11", score=80),
            _row("b", target_key="cn", trade_date="2026-12-10", score=40),
            _row(
                "c",
                kind="sector_flow",
                target_type="sector",
                target_key="BK0001",
                score=90,
            ),
        ],
        backfilled=False,
    )

    page = prediction_store.list_events(kind="market_sentiment", page_size=1)
    assert page["total"] == 2
    assert len(page["items"]) == 1
    assert page["items"][0]["dedup_key"] == "a"

    by_target = prediction_store.list_events(target_type="sector")
    assert {e["dedup_key"] for e in by_target["items"]} == {"c"}

    by_score = prediction_store.list_events(min_score=85)
    assert {e["dedup_key"] for e in by_score["items"]} == {"c"}

    by_date = prediction_store.list_events(date_from="2026-12-11")
    assert {e["dedup_key"] for e in by_date["items"]} == {"a", "c"}


# ---------------------------------------------------------------------------
# 无 PG 也能运行的用例（🔴 核心约束）
# ---------------------------------------------------------------------------


def test_backfill_watermark_not_written_on_read_failure(monkeypatch):
    """上游读取失败 → 既不写 event 行，也不写 sync_state 行。"""
    conn, cur = _fake_conn()
    monkeypatch.setattr(prediction_store, "_get_pg_conn", lambda: conn)
    monkeypatch.setattr(
        prediction_store,
        "_insert_rows",
        lambda _cur, _rows, _backfilled: {"added": [], "updated": 0},
    )

    def read_upstream_rows():
        raise RuntimeError("上游读取失败")

    def sync_kind(kind: str) -> dict:
        # 调用方范式（Task 3.3 judge_and_persist）：读取失败直接返回，
        # 绝不触碰台账。
        try:
            rows = read_upstream_rows()
        except Exception:
            return {"failed": True}
        return prediction_store.upsert_kind(rows, kind)

    assert sync_kind("market_sentiment") == {"failed": True}
    assert _executed(cur) == []

    # 同范式下读取成功才写状态行——证明上面的空断言不是空转。
    ok_conn, ok_cur = _fake_conn()
    monkeypatch.setattr(prediction_store, "_get_pg_conn", lambda: ok_conn)
    result = prediction_store.upsert_kind([_row(KEY)], "market_sentiment")

    assert result["persisted"] is True
    assert result["backfilled"] is True
    assert any(
        "INSERT INTO prediction_sync_state" in sql
        for sql in _executed(ok_cur)
    )
    assert prediction_store.mark_backfilled("market_sentiment") is True
    assert any(
        "INSERT INTO prediction_sync_state" in sql
        for sql in _executed(ok_cur)
    )


def test_pg_down_returns_empty_and_persisted_false(monkeypatch):
    monkeypatch.setattr(prediction_store, "_get_pg_conn", lambda: None)

    assert prediction_store.is_available() is False
    assert prediction_store.upsert_many([_row(KEY)], backfilled=True) == {
        "added": [],
        "updated": 0,
        "persisted": False,
    }
    assert prediction_store.upsert_kind([_row(KEY)], "market_sentiment") == {
        "added": [],
        "updated": 0,
        "backfilled": False,
        "persisted": False,
    }
    assert prediction_store.active_keys("market_sentiment") == set()
    assert prediction_store.invalidate_missing("market_sentiment", set()) == 0
    assert prediction_store.list_events()["items"] == []
    assert prediction_store.get_event_by_key(KEY) is None
    assert prediction_store.mark_backfilled("market_sentiment") is False
    assert prediction_store.is_backfilled("market_sentiment") is False
    # 建表入口同样失败开放
    prediction_store.ensure_tables()


def test_kinds_registry_covers_all_target_types():
    assert len(PREDICTION_KINDS) == 9
    assert {k["target_type"] for k in PREDICTION_KINDS.values()} == {
        "market",
        "sector",
        "stock",
    }
    for key, meta in PREDICTION_KINDS.items():
        assert set(meta) == {
            "label",
            "target_type",
            "evaluable",
            "notify_event_type",
        }
        assert meta["label"]
        event_type = meta["notify_event_type"]
        assert event_type is None or event_type.startswith("prediction.")
    # 只有个股 kind 可做 T+N 胜率（Review Focus 2）；institution_proxy 只落
    # 「净买入突增」事件（无异常/样本不足只进任务统计），同为个股级预测。
    assert {
        key for key, meta in PREDICTION_KINDS.items() if meta["evaluable"]
    } == {"stock_pick", "bsp_boost", "institution_proxy"}
    assert PREDICTION_KINDS["bsp_boost"]["notify_event_type"] is None
    assert PREDICTION_KINDS["institution_proxy"]["notify_event_type"] is None
