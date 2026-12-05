"""同步循环契约：首次回填、重启不重复、新信号只发一次、失效标记与失败隔离。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.signals import signal_store, sync

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def _row(key: str, kind: str = "bsp", **over) -> dict:
    row = {
        "kind": kind,
        "market": "cn",
        "code": "sz.000001",
        "kl_type": "K_DAY",
        "type": "1",
        "direction": "buy",
        "time_key": "2026-12-01 15:00",
        "dedup_key": key,
        "grade_score": 80.0,
        "payload": {"source_ref": "bsp_index"},
        "source_ref": "bsp_index",
    }
    row.update(over)
    return row


ROW_A = _row("bsp:a")
ROW_B = _row("bsp:b")
ROW_C = _row("bsp:c")
ROW_P = _row(
    "pattern:p", kind="pattern", type="w_bottom", source_ref="pattern_signal"
)


class _FakeAdapters:
    def __init__(self, bsp=None, pattern=None, strategy=None, monitor=None,
                 fail=()):
        self._data = {
            "bsp": list(bsp or []),
            "pattern": list(pattern or []),
            "strategy": list(strategy or []),
            "monitor": list(monitor or []),
        }
        self._fail = set(fail)

    def _rows(self, kind: str) -> list[dict]:
        if kind in self._fail:
            raise RuntimeError(f"{kind} 读取失败")
        return list(self._data[kind])

    def bsp_rows(self):
        return self._rows("bsp")

    def pattern_rows(self):
        return self._rows("pattern")

    def strategy_rows(self):
        return self._rows("strategy")

    def monitor_rows(self):
        return self._rows("monitor")


def _fake_adapters(**kwargs) -> _FakeAdapters:
    return _FakeAdapters(**kwargs)


def test_first_sync_backfills_without_events(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_B]))

    result = sync.sync_once()

    assert result["backfilled"] is True
    assert result["new"] == []
    assert result["updated"] == 0
    assert result["invalidated"] == 0
    assert result["failed"] == []
    event = signal_store.get_event_by_key(ROW_A["dedup_key"])
    assert event["backfilled"] is True


def test_sync_after_restart_emits_nothing_new(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_B]))
    sync.sync_once()
    first_seen = signal_store.get_event_by_key(ROW_A["dedup_key"])["first_seen_at"]

    result = sync.sync_once()

    assert result["new"] == []
    assert result["backfilled"] is False
    assert signal_store.get_event_by_key(
        ROW_A["dedup_key"]
    )["first_seen_at"] == first_seen


def test_truly_new_signal_is_emitted_once(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_B]))
    sync.sync_once()

    monkeypatch.setattr(
        sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_B, ROW_C])
    )
    first = sync.sync_once()

    assert [e["dedup_key"] for e in first["new"]] == [ROW_C["dedup_key"]]
    assert first["new"][0]["backfilled"] is False
    assert sync.sync_once()["new"] == []


def test_disappeared_signal_is_invalidated(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_B]))
    sync.sync_once()

    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A]))
    assert sync.sync_once()["invalidated"] == 1

    assert signal_store.get_event_by_key(ROW_B["dedup_key"])["status"] == (
        "invalidated"
    )
    assert signal_store.get_event_by_key(ROW_A["dedup_key"])["status"] == "active"


def test_one_failing_adapter_does_not_block_others(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    monkeypatch.setattr(
        sync,
        "adapters",
        _fake_adapters(bsp=[ROW_A], pattern=[ROW_P], fail={"bsp"}),
    )

    result = sync.sync_once()

    assert result["failed"] == ["bsp"]
    assert result["backfilled"] is True
    assert result["new"] == []
    assert signal_store.get_event_by_key(ROW_A["dedup_key"]) is None
    assert signal_store.get_event_by_key(ROW_P["dedup_key"]) is not None


def test_failed_adapter_does_not_invalidate_its_kind(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_B]))
    sync.sync_once()

    monkeypatch.setattr(
        sync, "adapters", _fake_adapters(bsp=[ROW_A], fail={"bsp"})
    )
    result = sync.sync_once()

    assert result["failed"] == ["bsp"]
    assert result["invalidated"] == 0
    assert signal_store.get_event_by_key(ROW_B["dedup_key"])["status"] == "active"
    assert signal_store.active_keys("bsp") == {"bsp:a", "bsp:b"}


def test_write_failure_does_not_invalidate_its_kind(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_B]))
    sync.sync_once()

    real_upsert_kind = signal_store.upsert_kind

    def fake_upsert_kind(rows, kind):
        if kind == "bsp":
            return {
                "added": [],
                "updated": 0,
                "backfilled": False,
                "persisted": False,
            }
        return real_upsert_kind(rows, kind)

    monkeypatch.setattr(signal_store, "upsert_kind", fake_upsert_kind)
    result = sync.sync_once()

    assert result["failed"] == ["bsp"]
    assert result["invalidated"] == 0
    assert signal_store.get_event_by_key(ROW_B["dedup_key"])["status"] == "active"


def test_failed_kind_backfills_on_next_success_without_events(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    # 首轮 bsp 读取失败：不得写该类的回填状态，也不得把历史当新信号
    monkeypatch.setattr(
        sync, "adapters", _fake_adapters(pattern=[ROW_P], fail={"bsp"})
    )
    first = sync.sync_once()

    assert first["failed"] == ["bsp"]
    assert signal_store.is_kind_backfilled("bsp") is False
    # pattern 本轮读取非空：已按其自身来源完成回填。
    assert signal_store.is_kind_backfilled("pattern") is True

    # 下一轮 bsp 恢复：历史按回填写入，不发事件
    monkeypatch.setattr(
        sync, "adapters", _fake_adapters(bsp=[ROW_A], pattern=[ROW_P])
    )
    second = sync.sync_once()

    assert second["new"] == []
    assert second["backfilled"] is True
    assert signal_store.get_event_by_key(ROW_A["dedup_key"])["backfilled"] is True
    assert signal_store.get_event_by_key(ROW_P["dedup_key"])["backfilled"] is True
    assert signal_store.is_kind_backfilled("bsp") is True
    assert signal_store.is_kind_backfilled("pattern") is True

    third = sync.sync_once()
    assert third["new"] == []
    assert third["backfilled"] is False


def test_all_empty_first_run_then_new_signal_emits_once(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    monkeypatch.setattr(sync, "adapters", _fake_adapters())

    first = sync.sync_once()

    # 首次读取为空：不写回填水位、不算回填完成。
    assert first["new"] == []
    assert first["backfilled"] is False
    for kind in ("bsp", "pattern", "strategy", "monitor"):
        assert signal_store.is_kind_backfilled(kind) is False

    # 历史积压到达：整批静默回填，不发事件。
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A]))
    backlog = sync.sync_once()

    assert backlog["new"] == []
    assert backlog["backfilled"] is True
    assert signal_store.get_event_by_key(ROW_A["dedup_key"])["backfilled"] is True
    assert signal_store.is_kind_backfilled("bsp") is True

    # 之后真正的新键只发一次。
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_C]))
    second = sync.sync_once()

    assert [e["dedup_key"] for e in second["new"]] == [ROW_C["dedup_key"]]
    assert second["backfilled"] is False
    assert signal_store.get_event_by_key(ROW_C["dedup_key"])["backfilled"] is False

    assert sync.sync_once()["new"] == []


def test_dispatch_new_events_sends_signal_messages(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    sent = []

    def fake_notify(msg):
        sent.append(msg)
        return []

    monkeypatch.setattr(sync, "notify", fake_notify)
    added = signal_store.upsert_many([ROW_A, ROW_P], backfilled=False)["added"]

    returned = sync.dispatch_new_events(added)

    assert returned == added
    assert [m.event_type for m in sent] == [
        "signal.new_bsp",
        "signal.new_pattern",
    ]
    assert sent[0].context["dedup_key"] == "bsp:a"
    assert sent[0].ref_id == added[0]["id"]


def test_dispatch_new_events_calls_alert_engine_when_present(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, signal_store, pg_conn)
    monkeypatch.setattr(sync, "notify", lambda msg: [])
    calls = []
    monkeypatch.setattr(
        sync.alert_engine,
        "on_new_events",
        lambda events: calls.append(events),
    )

    added = signal_store.upsert_many([ROW_A], backfilled=False)["added"]

    sync.dispatch_new_events(added)

    assert calls == [added]
