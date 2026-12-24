"""Notifier 分发契约：渠道隔离、接收者解析与跳过语义（不联网）。"""

from __future__ import annotations

from WebAPI.notify import notifier
from WebAPI.notify.channels.base import DeliveryResult


class _Recorder:
    """记录调用并返回固定结果的渠道替身。"""

    def __init__(self, name: str, ok: bool = True, error: str | None = None) -> None:
        self.name = name
        self.ok = ok
        self.error = error
        self.calls: list[tuple[str, str, str, str]] = []

    def send(self, target, title, body, fmt):
        self.calls.append((target, title, body, fmt))
        return DeliveryResult(ok=self.ok, error=self.error)


class _MetaRecorder(_Recorder):
    """in_app 风格：额外接收 ref_type/ref_id。"""

    accepts_meta = True

    def send(self, target, title, body, fmt, *, ref_type=None, ref_id=None):
        self.calls.append((target, title, body, fmt))
        self.meta = (ref_type, ref_id)
        return DeliveryResult(ok=True)


def _stub_route(monkeypatch, channels, min_role="viewer", enabled=True):
    monkeypatch.setattr(
        notifier.route_store,
        "get_route",
        lambda et: {
            "event_type": et,
            "channels": list(channels),
            "min_role": min_role,
            "enabled": enabled,
            "created_at": None,
        },
    )
    monkeypatch.setattr(
        notifier.route_store, "record_delivery", lambda **kw: {"id": 1, **kw}
    )
    # 默认空广播集合，测试不触达真实 system_store/PG；需要接收者的测试再覆盖。
    monkeypatch.setattr(
        notifier.system_store, "list_user_ids_with_min_role", lambda r: []
    )


def test_notify_channel_failure_is_isolated(monkeypatch):
    calls = []

    class Ok:
        name = "ok"

        def send(self, target, title, body, fmt):
            calls.append(("ok", target))
            return DeliveryResult(ok=True)

    class Bad:
        name = "bad"

        def send(self, target, title, body, fmt):
            calls.append(("bad", target))
            return DeliveryResult(ok=False, error="401")

    monkeypatch.setattr(notifier, "CHANNELS", {"ok": Ok(), "bad": Bad()})
    monkeypatch.setattr(
        notifier.route_store,
        "get_route",
        lambda et: {
            "event_type": et,
            "channels": ["bad", "ok"],
            "min_role": "viewer",
            "enabled": True,
        },
    )
    monkeypatch.setattr(
        notifier.route_store, "record_delivery", lambda **kw: {"id": 1, **kw}
    )
    monkeypatch.setattr(
        notifier.system_store, "list_user_ids_with_min_role", lambda r: [7]
    )

    out = notifier.notify(notifier.Message("task.failed", "t", "b"))

    assert [c[0] for c in calls] == ["bad", "ok"]  # bad 失败不影响 ok
    assert {d["status"] for d in out} == {"ok", "failed"}
    assert {d["error"] for d in out if d["status"] == "failed"} == {"401"}
    assert all(isinstance(d["latency_ms"], int) for d in out)


def test_disabled_or_empty_route_delivers_nothing(monkeypatch):
    channel = _Recorder("in_app")
    monkeypatch.setattr(notifier, "CHANNELS", {"in_app": channel})
    monkeypatch.setattr(
        notifier.system_store, "list_user_ids_with_min_role", lambda r: [7]
    )

    for kwargs in (
        {"channels": ["in_app"], "enabled": False},
        {"channels": [], "enabled": True},
    ):
        _stub_route(monkeypatch, kwargs["channels"], enabled=kwargs["enabled"])
        assert notifier.notify(notifier.Message("review.daily", "t", "b")) == []

    assert channel.calls == []


def test_per_recipient_channels_fan_out_and_external_sends_once(monkeypatch):
    in_app = _Recorder("in_app")
    hook = _Recorder("wecom_webhook")
    monkeypatch.setattr(
        notifier, "CHANNELS", {"in_app": in_app, "wecom_webhook": hook}
    )
    _stub_route(monkeypatch, ["in_app", "wecom_webhook"])
    monkeypatch.setattr(
        notifier.system_store, "list_user_ids_with_min_role", lambda r: [3, 5]
    )

    out = notifier.notify(notifier.Message("review.daily", "标题", "正文"))

    assert [c[0] for c in in_app.calls] == ["3", "5"]
    assert [c[0] for c in hook.calls] == [""]
    assert len(out) == 3


def test_owner_user_id_is_unicast(monkeypatch):
    in_app = _Recorder("in_app")
    hook = _Recorder("wecom_webhook")
    monkeypatch.setattr(
        notifier, "CHANNELS", {"in_app": in_app, "wecom_webhook": hook}
    )
    _stub_route(monkeypatch, ["in_app", "wecom_webhook"])
    broadcasts = []
    monkeypatch.setattr(
        notifier.system_store,
        "list_user_ids_with_min_role",
        lambda r: broadcasts.append(r) or [99],
    )

    notifier.notify(
        notifier.Message("alert.triggered", "t", "b", owner_user_id=9)
    )

    assert [c[0] for c in in_app.calls] == ["9"]
    assert broadcasts == []  # 单播不查广播接收者
    assert [c[0] for c in hook.calls] == [""]


def test_unbound_channel_is_skipped(monkeypatch):
    bot = _Recorder("wecom_bot", ok=False, error="unbound")
    monkeypatch.setattr(notifier, "CHANNELS", {"wecom_bot": bot})
    _stub_route(monkeypatch, ["wecom_bot"])
    monkeypatch.setattr(
        notifier.system_store, "list_user_ids_with_min_role", lambda r: [3]
    )

    out = notifier.notify(notifier.Message("alert.triggered", "t", "b"))

    assert [d["status"] for d in out] == ["skipped"]
    assert out[0]["error"] == "unbound"


def test_unconfigured_channel_is_skipped(monkeypatch):
    hook = _Recorder("wecom_webhook", ok=False, error="not configured")
    monkeypatch.setattr(notifier, "CHANNELS", {"wecom_webhook": hook})
    _stub_route(monkeypatch, ["wecom_webhook"])

    out = notifier.notify(notifier.Message("review.daily", "t", "b"))

    assert [d["status"] for d in out] == ["skipped"]


def test_channel_exception_is_recorded_failed(monkeypatch):
    class Boom:
        name = "boom"

        def send(self, target, title, body, fmt):
            raise RuntimeError("secret-bearing detail")

    monkeypatch.setattr(notifier, "CHANNELS", {"boom": Boom()})
    _stub_route(monkeypatch, ["boom"])

    out = notifier.notify(notifier.Message("task.failed", "t", "b"))

    assert [d["status"] for d in out] == ["failed"]
    assert "secret-bearing" not in (out[0]["error"] or "")


def test_non_delivery_result_does_not_abort_remaining_channels(monkeypatch):
    class NoneChannel:
        name = "none"

        def send(self, target, title, body, fmt):
            return None

    ok = _Recorder("ok")
    monkeypatch.setattr(
        notifier, "CHANNELS", {"none": NoneChannel(), "ok": ok}
    )
    _stub_route(monkeypatch, ["none", "ok"])

    out = notifier.notify(notifier.Message("task.failed", "t", "b"))

    assert len(ok.calls) == 1
    assert [d["status"] for d in out] == ["failed", "ok"]


def test_unknown_channel_is_recorded_failed(monkeypatch):
    monkeypatch.setattr(notifier, "CHANNELS", {})
    _stub_route(monkeypatch, ["nope"])

    out = notifier.notify(notifier.Message("task.failed", "t", "b"))

    assert [d["status"] for d in out] == ["failed"]
    assert out[0]["error"] == "unknown channel"


def test_route_lookup_failure_never_raises(monkeypatch):
    def _boom(event_type):
        raise RuntimeError("db down")

    monkeypatch.setattr(notifier.route_store, "get_route", _boom)

    assert notifier.notify(notifier.Message("task.failed", "t", "b")) == []


def test_recipient_lookup_failure_keeps_external_channels(monkeypatch):
    in_app = _Recorder("in_app")
    hook = _Recorder("wecom_webhook")
    monkeypatch.setattr(
        notifier, "CHANNELS", {"in_app": in_app, "wecom_webhook": hook}
    )
    _stub_route(monkeypatch, ["in_app", "wecom_webhook"])

    def _boom(min_role):
        raise RuntimeError("db down")

    monkeypatch.setattr(
        notifier.system_store, "list_user_ids_with_min_role", _boom
    )

    out = notifier.notify(notifier.Message("review.daily", "t", "b"))

    assert in_app.calls == []
    assert len(hook.calls) == 1
    assert [d["channel"] for d in out] == ["wecom_webhook"]


def test_in_app_receives_ref_metadata(monkeypatch):
    in_app = _MetaRecorder("in_app")
    monkeypatch.setattr(notifier, "CHANNELS", {"in_app": in_app})
    _stub_route(monkeypatch, ["in_app"])

    notifier.notify(
        notifier.Message(
            "alert.triggered",
            "t",
            "b",
            ref_type="alert_rule",
            ref_id=12,
            owner_user_id=5,
        )
    )

    assert in_app.meta == ("alert_rule", 12)


def test_delivery_records_event_key_and_task_id(monkeypatch):
    captured = []
    hook = _Recorder("wecom_webhook")
    monkeypatch.setattr(notifier, "CHANNELS", {"wecom_webhook": hook})
    monkeypatch.setattr(
        notifier.route_store,
        "get_route",
        lambda et: {
            "event_type": et,
            "channels": ["wecom_webhook"],
            "min_role": "viewer",
            "enabled": True,
        },
    )
    monkeypatch.setattr(
        notifier.route_store,
        "record_delivery",
        lambda **kw: captured.append(kw) or {"id": 1, **kw},
    )

    notifier.notify(
        notifier.Message(
            "task.failed",
            "t",
            "b",
            context={"event_key": "eod:2026-12-05", "task_id": 4},
        )
    )

    assert captured[0]["event_key"] == "eod:2026-12-05"
    assert captured[0]["task_id"] == 4


def test_record_delivery_failure_still_returns_records(monkeypatch):
    hook = _Recorder("wecom_webhook")
    monkeypatch.setattr(notifier, "CHANNELS", {"wecom_webhook": hook})

    def _boom(**kw):
        raise RuntimeError("db down")

    _stub_route(monkeypatch, ["wecom_webhook"])
    monkeypatch.setattr(notifier.route_store, "record_delivery", _boom)

    out = notifier.notify(notifier.Message("review.daily", "t", "b"))

    assert [d["status"] for d in out] == ["ok"]
    assert out[0]["id"] is None


def test_event_types_are_frozen():
    assert notifier.EVENT_TYPES == (
        "signal.new_bsp",
        "signal.new_pattern",
        "signal.new_strategy",
        "alert.triggered",
        "task.failed",
        "review.daily",
        "system.data_source_down",
        # Phase 4 Task 4.5
        "prediction.market_sentiment",
        "prediction.sector_flow",
        "prediction.sector_mainline",
        "prediction.sector_ebb",
        "prediction.sector_divergence",
        "dev.job",
    )


def test_message_defaults():
    message = notifier.Message("task.failed", "t", "b")
    assert message.ref_type is None
    assert message.ref_id is None
    assert message.owner_user_id is None
    assert message.context == {}
