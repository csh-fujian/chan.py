"""提案工具：仅 csh 可登记；owner/身份只取服务端注入。"""

from __future__ import annotations

from WebAPI.agents.tools import dev_tools


def _call(**over):
    data = {
        "is_super_admin": True,
        "user_id": 7,
        "wecom_userid": "csh",
        "session_id": 11,
        "channel": "wecom",
        "current_text": "给系统加个功能",
    }
    data.update(over)
    return data


def test_propose_code_change_creates_proposal_with_server_context(monkeypatch):
    captured: dict = {}

    def _create(**kwargs):
        captured.update(kwargs)
        return {"id": 21}

    monkeypatch.setattr(dev_tools.job_store, "create_proposal", _create)

    text = dev_tools.propose_code_change(
        summary="加个功能",
        plan="改 WebAPI",
        validation="跑测试",
        **_call(),
    )

    assert captured["kind"] == "code_change"
    assert captured["user_id"] == 7
    assert captured["wecom_userid"] == "csh"
    assert captured["session_id"] == 11
    assert captured["channel"] == "wecom"
    assert captured["title"] == "加个功能"
    assert captured["request_text"] == "给系统加个功能"
    assert "#21" in text
    assert "确认修改 21" in text


def test_propose_denied_for_non_superadmin_or_web(monkeypatch):
    monkeypatch.setattr(
        dev_tools.job_store,
        "create_proposal",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("不应创建")),
    )

    denied = dev_tools.propose_code_change(
        summary="x", plan="y", validation="z", **_call(is_super_admin=False)
    )
    assert "超级管理员" in denied
    denied_web = dev_tools.propose_code_change(
        summary="x", plan="y", validation="z", **_call(channel="web")
    )
    assert "超级管理员" in denied_web


def test_propose_store_failure_does_not_invent_id(monkeypatch):
    monkeypatch.setattr(dev_tools.job_store, "create_proposal", lambda **kw: None)

    text = dev_tools.propose_code_change(
        summary="x", plan="y", validation="z", **_call()
    )

    assert "失败" in text
    assert "#" not in text


def test_request_git_push_registers_push_proposal(monkeypatch):
    captured: dict = {}

    def _create(**kwargs):
        captured.update(kwargs)
        return {"id": 22}

    monkeypatch.setattr(dev_tools.job_store, "create_proposal", _create)

    text = dev_tools.request_git_push("upstream", "main", **_call())

    assert captured["kind"] == "git_push"
    assert captured["remote"] == "upstream"
    assert captured["base_branch"] == "main"
    assert "#22" in text
    assert "确认修改 22" in text
