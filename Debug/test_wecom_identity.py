# -*- coding: utf-8 -*-
"""
企微设置 / 身份绑定 / agent 配置存储冒烟测试。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_wecom_identity.py

依赖本机 PG（PG_DSN 可覆盖）。测试使用唯一后缀创建临时用户与临时
setting/agent 行，结束时按 FK 顺序清理 wecom_identity → app_user，
临时 setting/agent 行同样删除；断言失败也清理。
"""

import os

os.environ.setdefault(
    "PG_DSN",
    "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres",
)

import time
import uuid

import psycopg2

from WebAPI import auth, system_store
from WebAPI.wecom import agent_store, identity, settings

SUFFIX = "%s%s" % (int(time.time()), uuid.uuid4().hex[:6])
TEMP_SETTING_KEY = "_test.setting.%s" % SUFFIX
TEMP_AGENT_KEY = "_test.agent.%s" % SUFFIX

CREATED_USER_IDS: list[int] = []


def _conn():
    """测试自用的原始 PG 连接（清理/直查用，不走 DAO）。"""
    return psycopg2.connect(os.environ["PG_DSN"])


def _delete_identity_rows(user_ids: list[int]) -> None:
    """删除测试用户的 identity 行（app_user FK 前置清理）。

    表可能尚未创建（测试在早期步骤失败），先查 to_regclass 避免清理报错
    覆盖原始断言异常。
    """
    if not user_ids:
        return
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('wecom_identity')")
            if cur.fetchone()[0] is None:
                return
            cur.execute(
                "DELETE FROM wecom_identity WHERE user_id = ANY(%s)", (user_ids,)
            )
        conn.commit()
    finally:
        conn.close()


def _purge_temp_rows() -> None:
    """删除临时 setting / agent_config 行。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            for table in ("wecom_setting", "agent_config"):
                cur.execute("SELECT to_regclass(%s)", (table,))
                if cur.fetchone()[0] is None:
                    continue
                if table == "wecom_setting":
                    cur.execute(
                        "DELETE FROM wecom_setting WHERE key = %s",
                        (TEMP_SETTING_KEY,),
                    )
                else:
                    cur.execute(
                        "DELETE FROM agent_config WHERE key = %s",
                        (TEMP_AGENT_KEY,),
                    )
        conn.commit()
    finally:
        conn.close()


def _cleanup() -> None:
    """删除测试用户与临时行；单个失败不阻断其余清理，也不掩盖原始异常。"""
    try:
        _delete_identity_rows(CREATED_USER_IDS)
    except Exception as e:
        print("[cleanup][WARN] 删除 identity 行失败: %s" % e)
    for user_id in CREATED_USER_IDS:
        try:
            system_store.delete_user(user_id)
        except Exception as e:  # 已删除/被保护均不阻断收尾
            print("[cleanup][WARN] 删除用户 %s 失败: %s" % (user_id, e))
    try:
        _purge_temp_rows()
    except Exception as e:
        print("[cleanup][WARN] 删除临时 setting/agent 行失败: %s" % e)


def _check_settings() -> None:
    """默认值合并、role_limit、set_setting 覆盖。"""
    assert settings.get_setting("default_role") == "viewer"
    assert settings.get_setting("max_history_turns") == 8
    assert settings.get_setting("router_confidence_min") == 0.6
    assert settings.get_setting("limit.viewer") == {
        "per_minute": 6,
        "per_day": 200,
        "llm_timeout": 90,
    }, settings.get_setting("limit.viewer")
    assert settings.get_setting("no.such.key") is None
    assert settings.get_setting("no.such.key", "fallback") == "fallback"

    merged = settings.all_settings()
    for key in (
        "default_role",
        "limit.viewer",
        "limit.trader",
        "limit.admin",
        "max_history_turns",
        "router_confidence_min",
    ):
        assert key in merged, (key, merged)

    assert settings.role_limit("admin", True) == {
        "per_minute": None,
        "per_day": None,
        "llm_timeout": 180,
    }, settings.role_limit("admin", True)
    assert settings.role_limit("trader", False) == {
        "per_minute": 12,
        "per_day": 500,
        "llm_timeout": 120,
    }
    assert settings.role_limit("viewer", False) == {
        "per_minute": 6,
        "per_day": 200,
        "llm_timeout": 90,
    }
    unknown = settings.role_limit("no_such_role", False)
    assert unknown == settings.role_limit("viewer", False), unknown
    assert set(unknown) == {"per_minute", "per_day", "llm_timeout"}, unknown
    print("[1] settings 默认值 / role_limit ok")

    # set_setting 覆盖后 get_setting / all_settings 生效（临时键，收尾删除）
    assert settings.get_setting(TEMP_SETTING_KEY) is None
    settings.set_setting(TEMP_SETTING_KEY, {"a": 1, "b": None})
    assert settings.get_setting(TEMP_SETTING_KEY) == {"a": 1, "b": None}
    assert settings.all_settings()[TEMP_SETTING_KEY] == {"a": 1, "b": None}

    settings.set_setting(TEMP_SETTING_KEY, "scalar")
    assert settings.get_setting(TEMP_SETTING_KEY) == "scalar"
    print("[2] set_setting 覆盖 ok")


def _auto_provision_user(wecom_userid: str, display_name: str) -> dict:
    """调用 auto_provision 并登记 created id 以便清理。"""
    user = identity.auto_provision(wecom_userid, display_name)
    CREATED_USER_IDS.append(user["id"])
    return user


def _check_auto_provision() -> tuple[str, dict]:
    """自动建档 + 幂等 + find 命中。"""
    wecom_userid = "smk_auto_%s" % SUFFIX
    user = _auto_provision_user(wecom_userid, "冒烟甲")
    assert user["username"] == "wecom_%s" % wecom_userid, user
    assert user["nickname"] == "冒烟甲", user
    assert user["role"] == "viewer", user
    assert user["enabled"] is True, user
    assert user["blocked"] is False, user
    assert user["wecom_userid"] == wecom_userid, user
    assert isinstance(user["id"], int), user

    found = identity.find_user_by_wecom_userid(wecom_userid)
    assert found is not None, found
    assert found == user, (found, user)

    # 幂等：重复调用绑定同一用户，不报唯一冲突
    again = identity.auto_provision(wecom_userid, "冒烟甲")
    assert again["id"] == user["id"], (again, user)

    assert identity.find_user_by_wecom_userid("smk_missing_%s" % SUFFIX) is None
    print("[3] auto_provision 建档 / 幂等 / find ok")
    return wecom_userid, user


def _check_bind_repoint(wecom_userid: str, auto_user: dict) -> dict:
    """改绑到已有用户：旧 wecom_ 自动建档用户被停用，identity 指向新用户。"""
    existing = system_store.create_user(
        username="smk_existing_%s" % SUFFIX,
        nickname="已有用户",
        password_hash=auth.hash_password("x" * 12),
        role_code="trader",
    )
    CREATED_USER_IDS.append(existing["id"])

    identity.bind_identity(existing["id"], wecom_userid, "改名后")
    found = identity.find_user_by_wecom_userid(wecom_userid)
    assert found is not None, found
    assert found["id"] == existing["id"], found
    assert found["username"] == existing["username"], found
    assert found["role"] == "trader", found
    assert found["enabled"] is True, found

    old = system_store.get_user(auto_user["id"])
    assert old is not None and old["status"] == "disabled", old
    print("[4] bind_identity 改绑 / 旧 wecom_ 用户停用 ok")
    return existing


def _check_rebind_other_userid(existing: dict, first_userid: str) -> str:
    """目标用户已绑另一 userid：旧绑定删除，新 userid 指向目标用户。"""
    second_userid = "smk_auto2_%s" % SUFFIX
    second_user = _auto_provision_user(second_userid, "冒烟乙")

    identity.bind_identity(existing["id"], second_userid)
    assert identity.find_user_by_wecom_userid(first_userid) is None
    found = identity.find_user_by_wecom_userid(second_userid)
    assert found is not None and found["id"] == existing["id"], found

    old = system_store.get_user(second_user["id"])
    assert old is not None and old["status"] == "disabled", old
    print("[5] 换 bind 目标 userid / 旧绑定删除 ok")
    return second_userid


def _check_blocked_and_list(existing: dict, wecom_userid: str) -> None:
    """封禁标记与身份列表字段。"""
    identity.set_blocked(existing["id"], True)
    found = identity.find_user_by_wecom_userid(wecom_userid)
    assert found is not None and found["blocked"] is True, found
    assert found["enabled"] is True, found

    identity.set_blocked(existing["id"], False)
    found = identity.find_user_by_wecom_userid(wecom_userid)
    assert found is not None and found["blocked"] is False, found
    print("[6] set_blocked ok")

    rows = identity.list_identities()
    row = next(
        (r for r in rows if r["wecom_userid"] == wecom_userid), None
    )
    assert row is not None, rows
    assert row["user_id"] == existing["id"], row
    assert row["blocked"] is False, row
    expected_keys = {
        "user_id",
        "wecom_userid",
        "chat_id",
        "display_name",
        "blocked",
        "first_seen_at",
        "last_seen_at",
        "username",
        "nickname",
        "role",
        "enabled",
    }
    assert expected_keys <= set(row), set(row)
    assert isinstance(row["first_seen_at"], int), row
    assert isinstance(row["last_seen_at"], int), row
    print("[7] list_identities ok")


def _check_agent_store() -> None:
    """种子 5 键 + upsert 覆盖。"""
    overrides = agent_store.load_agent_overrides()
    for key in ("structure", "market", "monitor", "helper", "fallback"):
        assert key in overrides, (key, overrides)
        entry = overrides[key]
        assert set(entry) == {"name", "system_prompt", "enabled"}, entry
        assert isinstance(entry["name"], str) and entry["name"], entry
        assert isinstance(entry["system_prompt"], str), entry
        assert isinstance(entry["enabled"], bool), entry

    agent_store.upsert_agent(TEMP_AGENT_KEY, "临时助手", "临时提示词", False)
    entry = agent_store.load_agent_overrides()[TEMP_AGENT_KEY]
    assert entry == {
        "name": "临时助手",
        "system_prompt": "临时提示词",
        "enabled": False,
    }, entry

    agent_store.upsert_agent(TEMP_AGENT_KEY, "临时助手2", "", True)
    entry = agent_store.load_agent_overrides()[TEMP_AGENT_KEY]
    assert entry == {
        "name": "临时助手2",
        "system_prompt": "",
        "enabled": True,
    }, entry
    print("[8] agent_store 种子 / upsert ok")


def main() -> None:
    try:
        _check_settings()
        first_userid, auto_user = _check_auto_provision()
        existing = _check_bind_repoint(first_userid, auto_user)
        second_userid = _check_rebind_other_userid(existing, first_userid)
        _check_blocked_and_list(existing, second_userid)
        _check_agent_store()
    finally:
        _cleanup()
        print("[cleanup] 测试用户与临时行已清理")

    print("ALL PASS")


if __name__ == "__main__":
    main()
