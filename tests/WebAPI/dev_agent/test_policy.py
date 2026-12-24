"""写死授权：只允许企微 csh 的管理员执行代码/推送/重启类操作。"""

from __future__ import annotations

from WebAPI.dev_agent import policy


def _user(**over):
    user = {
        "id": 1,
        "username": "csh",
        "wecom_userid": "csh",
        "role": "admin",
        "is_admin": True,
        "enabled": True,
        "blocked": False,
    }
    user.update(over)
    return user


def test_csh_wecom_admin_is_allowed():
    assert policy.SUPER_ADMIN_WECOM_IDS == frozenset({"csh", "ChiShengHeng"})
    assert policy.is_super_admin(_user(wecom_userid="csh"), "wecom") is True
    assert policy.is_super_admin(_user(wecom_userid="ChiShengHeng"), "wecom") is True


def test_other_admin_and_non_admin_are_denied():
    assert policy.is_super_admin(_user(wecom_userid="other"), "wecom") is False
    assert policy.is_super_admin(_user(role="trader", is_admin=False), "wecom") is False


def test_disabled_or_blocked_or_unbound_are_denied():
    assert policy.is_super_admin(_user(enabled=False), "wecom") is False
    assert policy.is_super_admin(_user(blocked=True), "wecom") is False
    assert policy.is_super_admin(_user(wecom_userid=""), "wecom") is False
    assert policy.is_super_admin(_user(), None) is False


def test_web_channel_is_denied_even_for_csh():
    assert policy.is_super_admin(_user(), "web") is False
    assert policy.is_super_admin(_user(), "WECOM") is True


def test_missing_fields_are_denied():
    assert policy.is_super_admin(None, "wecom") is False
    assert policy.is_super_admin({}, "wecom") is False
