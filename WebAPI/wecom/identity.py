# -*- coding: utf-8 -*-
"""
企微身份绑定 DAO — wecom_identity ↔ app_user（design §7.1 / §9.1）。

职责：
- 按企微 userid 解析已绑定用户（enabled / blocked 原样返回，由调用方拒答）
- 首次来信自动建档（确定性 username=wecom_<userid>，缺省 viewer 角色）
- 管理员改绑（可把企微身份指向已有 Web 账号；旧 wecom_ 自动建档用户停用）
- 封禁标记与身份列表

连接约定与 qa_store / session_store 一致：强依赖 PG——连接失败直接 503、
不做内存回退；惰性建表 + 原生 SQL（psycopg2）。
"""

import logging
import secrets
from typing import Any, Optional

from fastapi import HTTPException

from .. import system_store
from ..auth import hash_password
from ..config import PG_DSN

log = logging.getLogger("wecom.identity")

_USER_COLS = (
    "u.id, u.username, u.display_name, r.code, r.is_admin, u.enabled, i.blocked, i.wecom_userid"
)

# 自动建档用户名的前缀；改绑时据此判断是否停用旧用户
_AUTO_USERNAME_PREFIX = "wecom_"


def _get_pg_conn():
    """获取 PG 连接，PG_DSN 未配置或 PG 不可达时抛 503（无内存回退）。"""
    if not PG_DSN:
        raise HTTPException(status_code=503, detail="数据库暂时不可用，请稍后重试")
    import psycopg2

    try:
        return psycopg2.connect(PG_DSN)
    except psycopg2.OperationalError as e:
        log.warning("PG 不可达: %s", e)
        raise HTTPException(
            status_code=503, detail="数据库暂时不可用，请稍后重试"
        ) from e


def _ensure_tables():
    """惰性建表（与 update-win.sql 的幂等 DDL 一致）。"""
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS wecom_identity (
                    user_id       INTEGER PRIMARY KEY REFERENCES app_user(id),
                    wecom_userid  VARCHAR NOT NULL,
                    chat_id       VARCHAR NOT NULL DEFAULT '',
                    display_name  VARCHAR NOT NULL DEFAULT '',
                    blocked       BOOLEAN NOT NULL DEFAULT FALSE,
                    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CONSTRAINT uq_wecom_identity_userid UNIQUE (wecom_userid)
                )
                """
            )
        conn.commit()
    finally:
        conn.close()


# ---- 行转换 ----

def _ms_epoch(dt) -> Optional[int]:
    """TIMESTAMPTZ → 毫秒 epoch 数字。"""
    if dt is None:
        return None
    return int(dt.timestamp() * 1000)


def _row_to_user(row: tuple) -> dict[str, Any]:
    """(id, username, display_name, role_code, role_is_admin, enabled, blocked,
    wecom_userid) → dict。"""
    (
        user_id,
        username,
        nickname,
        role_code,
        role_is_admin,
        enabled,
        blocked,
        wecom_userid,
    ) = row
    return {
        "id": user_id,
        "username": username,
        "nickname": nickname,
        "role": role_code,
        "is_admin": bool(role_is_admin),
        "enabled": enabled,
        "blocked": blocked,
        "wecom_userid": wecom_userid,
    }


def _find_user_id_by_username(cur, username: str) -> Optional[int]:
    """按 username 查 app_user.id（半途建档/并发兜底）。"""
    cur.execute("SELECT id FROM app_user WHERE username = %s", (username,))
    row = cur.fetchone()
    return row[0] if row else None


# ---- 查询 ----

def find_user_by_wecom_userid(wecom_userid: str) -> Optional[dict[str, Any]]:
    """按企微 userid 取绑定用户；未绑定 → None。

    返回 {id, username, nickname, role, is_admin, enabled, blocked, wecom_userid}，
    enabled=false 或 blocked=true 也在结果中标记，由调用方决定拒答。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT {_USER_COLS}
                    FROM wecom_identity i
                    JOIN app_user u ON u.id = i.user_id
                    JOIN role r ON r.id = u.role_id
                    WHERE i.wecom_userid = %s""",
                (wecom_userid,),
            )
            row = cur.fetchone()
        return _row_to_user(row) if row else None
    finally:
        conn.close()


def list_identities() -> list[dict[str, Any]]:
    """全部身份绑定（含用户与角色信息，按首次绑定时间排序）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT i.user_id, i.wecom_userid, i.chat_id, i.display_name,
                          i.blocked, i.first_seen_at, i.last_seen_at,
                          u.username, u.display_name, r.code, r.is_admin, u.enabled
                   FROM wecom_identity i
                   JOIN app_user u ON u.id = i.user_id
                   JOIN role r ON r.id = u.role_id
                   ORDER BY i.first_seen_at ASC, i.user_id ASC"""
            )
            rows = cur.fetchall()
        return [
            {
                "user_id": r[0],
                "wecom_userid": r[1],
                "chat_id": r[2],
                "display_name": r[3],
                "blocked": r[4],
                "first_seen_at": _ms_epoch(r[5]),
                "last_seen_at": _ms_epoch(r[6]),
                "username": r[7],
                "nickname": r[8],
                "role": r[9],
                "is_admin": bool(r[10]),
                "enabled": r[11],
            }
            for r in rows
        ]
    finally:
        conn.close()


# ---- 写操作 ----

def auto_provision(wecom_userid: str, display_name: str) -> dict[str, Any]:
    """首次来信自动建档并绑定，返回绑定用户（同 find 结构）。

    幂等：同一 userid 已绑定直接返回；确定性 username 已存在（半途建档/
    并发）时改为绑定该用户，不因唯一冲突报错。
    """
    found = find_user_by_wecom_userid(wecom_userid)
    if found is not None:
        return found

    username = "%s%s" % (_AUTO_USERNAME_PREFIX, wecom_userid)
    nickname = display_name or wecom_userid

    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            user_id = _find_user_id_by_username(cur, username)
    finally:
        conn.close()

    if user_id is None:
        role_code = _default_role()
        try:
            created = system_store.create_user(
                username=username,
                nickname=nickname,
                password_hash=hash_password(secrets.token_urlsafe(16)),
                role_code=role_code,
            )
            user_id = created["id"]
        except HTTPException as e:
            if e.status_code != 409:
                raise
            # 并发建档：回查已存在的同名用户并绑定
            conn = _get_pg_conn()
            try:
                with conn.cursor() as cur:
                    user_id = _find_user_id_by_username(cur, username)
            finally:
                conn.close()
            if user_id is None:
                raise
        log.info("企微自动建档: userid=%s user_id=%s", wecom_userid, user_id)

    bind_identity(user_id, wecom_userid, display_name or "")
    result = find_user_by_wecom_userid(wecom_userid)
    if result is None:  # 防御：绑定后必可查出
        raise HTTPException(status_code=500, detail="企微身份绑定失败")
    return result


def _default_role() -> str:
    """自动建档角色：settings.default_role，缺省 viewer。"""
    from . import settings

    return settings.get_setting("default_role") or "viewer"


def bind_identity(user_id: int, wecom_userid: str, display_name: str = "") -> None:
    """把企微 userid 绑定到 app_user（upsert）。

    - 目标用户已绑其它 userid：先删其旧绑定
    - 该 userid 已绑其它用户：删旧绑定；旧用户是 wecom_ 自动建档则停用
    """
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM wecom_identity WHERE user_id = %s AND wecom_userid <> %s",
                (user_id, wecom_userid),
            )
            cur.execute(
                """SELECT user_id FROM wecom_identity
                   WHERE wecom_userid = %s AND user_id <> %s""",
                (wecom_userid, user_id),
            )
            row = cur.fetchone()
            if row is not None:
                old_user_id = row[0]
                cur.execute("SELECT username FROM app_user WHERE id = %s", (old_user_id,))
                old = cur.fetchone()
                if old is not None and old[0].startswith(_AUTO_USERNAME_PREFIX):
                    cur.execute(
                        "UPDATE app_user SET enabled = FALSE WHERE id = %s",
                        (old_user_id,),
                    )
                cur.execute(
                    "DELETE FROM wecom_identity WHERE user_id = %s", (old_user_id,)
                )

            cur.execute(
                """INSERT INTO wecom_identity (user_id, wecom_userid, display_name)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (user_id) DO UPDATE
                       SET wecom_userid = EXCLUDED.wecom_userid,
                           display_name = CASE
                               WHEN EXCLUDED.display_name = ''
                                   THEN wecom_identity.display_name
                               ELSE EXCLUDED.display_name
                           END,
                           last_seen_at = NOW()""",
                (user_id, wecom_userid, display_name),
            )
        conn.commit()
    finally:
        conn.close()


def touch_identity(user_id: int, chat_id: str = "") -> None:
    """刷新身份最近活跃时间；chat_id 非空时一并更新（主动消息需要它）。

    每条消息都会调用，属于观测数据：调用方应容忍失败。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            if chat_id:
                cur.execute(
                    """UPDATE wecom_identity
                       SET last_seen_at = NOW(), chat_id = %s
                       WHERE user_id = %s""",
                    (chat_id, user_id),
                )
            else:
                cur.execute(
                    "UPDATE wecom_identity SET last_seen_at = NOW() WHERE user_id = %s",
                    (user_id,),
                )
        conn.commit()
    finally:
        conn.close()


def set_blocked(user_id: int, blocked: bool) -> None:
    """设置身份封禁标记（无绑定行时无副作用）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE wecom_identity SET blocked = %s WHERE user_id = %s",
                (blocked, user_id),
            )
        conn.commit()
    finally:
        conn.close()


def unbind_identity(user_id: int) -> bool:
    """删除该用户的企微身份绑定行；返回是否命中。

    只解除绑定，**不删除** app_user——Web 账号可能仍在使用，删除 app_user
    属于用户管理接口的职责（管理页解绑后用户仍可登录 Web）。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM wecom_identity WHERE user_id = %s", (user_id,))
            hit = cur.rowcount > 0
        conn.commit()
        return hit
    finally:
        conn.close()
