# -*- coding: utf-8 -*-
"""超级管理员写死授权。

授权名单 MUST 写死在代码中（用户明确要求）：只允许企业微信身份 ``csh`` / ``ChiShengHeng``
且账号启用、未被封禁、角色为管理员时，才可执行改代码 / git 推送 / 重启类操作。
不读取数据库设置，不提供通过接口修改名单的入口。
"""

from __future__ import annotations

from typing import Any

#: 写死的企微 userid 白名单（仅限本人账号 csh / ChiShengHeng）。改动需改代码并重启。
SUPER_ADMIN_WECOM_IDS = frozenset({"csh", "ChiShengHeng"})


def is_super_admin(user: dict[str, Any] | None, channel: str | None) -> bool:
    """当前用户是否满足改代码/推送/重启的硬编码授权条件。"""
    if str(channel or "").strip().lower() != "wecom":
        return False
    if not isinstance(user, dict):
        return False
    wecom_userid = str(user.get("wecom_userid") or "").strip()
    if wecom_userid not in SUPER_ADMIN_WECOM_IDS:
        return False
    if not user.get("enabled"):
        return False
    if user.get("blocked"):
        return False
    role = str(user.get("role") or "").strip().lower()
    return role == "admin" or bool(user.get("is_admin"))


__all__ = ["SUPER_ADMIN_WECOM_IDS", "is_super_admin"]
