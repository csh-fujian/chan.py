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

import asyncio
import time
import uuid

import psycopg2

from WebAPI import auth, system_store
from WebAPI.agents import pipeline
from WebAPI.wecom import agent_store, bot, handler, identity, settings

SUFFIX = "%s%s" % (int(time.time()), uuid.uuid4().hex[:6])
TEMP_SETTING_KEY = "_test.setting.%s" % SUFFIX
TEMP_AGENT_KEY = "_test.agent.%s" % SUFFIX
CUSTOM_ROLE_CODE = "_test_ops_%s" % SUFFIX
CUSTOM_WECOM_USERID = "smk_ops_%s" % SUFFIX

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


def _check_custom_admin_role() -> None:
    """自定义 is_admin=TRUE 角色：身份链带回 is_admin，限流不限、可写自选、可收通知。"""
    rid = None
    uid = None
    orig_add = handler.add_watchlist
    orig_run = pipeline.run
    orig_list = identity.list_identities

    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO role (id, name, code, description, is_admin)
                   VALUES ((SELECT COALESCE(MAX(id), 0) + 1 FROM role), %s, %s, %s, TRUE)
                   RETURNING id""",
                ("测试运营管理员", CUSTOM_ROLE_CODE, "临时自定义管理员角色"),
            )
            rid = cur.fetchone()[0]
        conn.commit()
    finally:
        conn.close()

    try:
        created = system_store.create_user(
            username="smk_ops_user_%s" % SUFFIX,
            nickname="运营管理员",
            password_hash=auth.hash_password("x" * 12),
            role_code=CUSTOM_ROLE_CODE,
        )
        uid = created["id"]
        identity.bind_identity(uid, CUSTOM_WECOM_USERID, "运营管理员")

        found = identity.find_user_by_wecom_userid(CUSTOM_WECOM_USERID)
        assert found is not None and found["is_admin"] is True, found
        assert found["role"] == CUSTOM_ROLE_CODE, found

        rows = identity.list_identities()
        row = next(r for r in rows if r["wecom_userid"] == CUSTOM_WECOM_USERID)
        assert row["is_admin"] is True and row["role"] == CUSTOM_ROLE_CODE, row

        # 自定义管理员角色走 admin 限流档：全 None（不限）
        assert settings.role_limit(found["role"], found["is_admin"]) == {
            "per_minute": None,
            "per_day": None,
            "llm_timeout": 180,
        }, settings.role_limit(found["role"], found["is_admin"])

        async def _run() -> None:
            wl_calls: list[tuple] = []

            def fake_add(code, user_role):
                wl_calls.append((code, user_role))
                return "已从自选加入：%s" % code

            async def fake_run(user, session, text, on_delta):
                await on_delta("回答")
                return {
                    "message": {"content": "回答", "status": "ok"},
                    "route": None,
                }

            class Rec:
                def __init__(self):
                    self.chunks: list[tuple] = []

                async def __call__(self, text, is_stream, req_id):
                    self.chunks.append((text, is_stream, req_id))

                def joined(self) -> str:
                    return "".join(t for t, _, _ in self.chunks)

            handler.add_watchlist = fake_add
            pipeline.run = fake_run
            try:
                # 自选写权限：自定义 is_admin 应放行
                rec = Rec()
                await handler.handle_message(
                    handler.Frame(
                        userid=CUSTOM_WECOM_USERID,
                        display_name="运营管理员",
                        msg_type="text",
                        text="自选 加 000001",
                        msg_id=uuid.uuid4().hex,
                        req_id=uuid.uuid4().hex,
                        chat_id="",
                    ),
                    rec,
                )
                assert wl_calls == [("sz.000001", CUSTOM_ROLE_CODE)], wl_calls
                assert "已从自选加入" in rec.joined(), rec.chunks

                # 不限流：连续 8 条都不应出现「问得太快」
                for i in range(8):
                    rec = Rec()
                    await handler.handle_message(
                        handler.Frame(
                            userid=CUSTOM_WECOM_USERID,
                            display_name="运营管理员",
                            msg_type="text",
                            text="自定义管理员第 %d 问" % i,
                            msg_id=uuid.uuid4().hex,
                            req_id=uuid.uuid4().hex,
                            chat_id="",
                        ),
                        rec,
                    )
                    assert "问得太快" not in rec.joined(), (i, rec.chunks)
            finally:
                handler.add_watchlist = orig_add
                pipeline.run = orig_run

            # 通知目标：chat_id 为空的预绑定管理员回退 wecom_userid
            class FakeClient:
                def __init__(self):
                    self.sent: list[tuple] = []

                async def send_message(self, chatid, body):
                    self.sent.append((chatid, body))

            fake = FakeClient()
            wecom_bot = bot.WeComBot(client=fake)
            await wecom_bot.notify_admins("自定义管理员通知")
            targets = [chat for chat, _ in fake.sent]
            assert CUSTOM_WECOM_USERID in targets, targets

        asyncio.run(_run())
        print("[7b] 自定义 is_admin 角色：限流/自选/通知 ok")
    finally:
        identity.list_identities = orig_list
        _delete_identity_rows([uid] if uid else [])
        conn = _conn()
        try:
            with conn.cursor() as cur:
                for table in ("qa_message", "qa_session"):
                    cur.execute("SELECT to_regclass(%s)", (table,))
                    if cur.fetchone()[0] is None:
                        continue
                    cur.execute(
                        "DELETE FROM %s WHERE user_id = %%s" % table, (uid,)
                    )
                if uid is not None:
                    cur.execute("DELETE FROM app_user WHERE id = %s", (uid,))
                if rid is not None:
                    cur.execute("DELETE FROM role WHERE id = %s", (rid,))
            conn.commit()
        finally:
            conn.close()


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
        _check_custom_admin_role()
        _check_agent_store()
    finally:
        _cleanup()
        print("[cleanup] 测试用户与临时行已清理")

    print("ALL PASS")


if __name__ == "__main__":
    main()
