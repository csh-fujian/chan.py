"""权限种子与守卫契约。

pg_conn 夹具建的是空 schema，因此这里按 init.sql 的列定义建最小 RBAC 三表，
再验证 ensure_permission_seeds 的幂等性、按角色的授权范围，以及不删除既有授权。
"""

from __future__ import annotations

import os

import pytest
from fastapi import HTTPException

from tests.conftest import use_pg
from WebAPI import auth, system_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


# init.sql Part 3 的列定义（最小忠实子集）
_DDL = (
    """CREATE TABLE role (
           id          SERIAL PRIMARY KEY,
           name        VARCHAR NOT NULL DEFAULT '',
           code        VARCHAR NOT NULL,
           description VARCHAR NOT NULL DEFAULT '',
           is_admin    BOOLEAN NOT NULL DEFAULT FALSE,
           created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
           CONSTRAINT uq_role_code UNIQUE (code)
       )""",
    """CREATE TABLE permission (
           id          SERIAL PRIMARY KEY,
           code        VARCHAR NOT NULL,
           name        VARCHAR NOT NULL DEFAULT '',
           type        VARCHAR NOT NULL DEFAULT 'menu',
           CONSTRAINT uq_perm_code UNIQUE (code),
           CONSTRAINT chk_perm_type CHECK (type IN ('menu', 'button'))
       )""",
    """CREATE TABLE role_permission (
           id              SERIAL PRIMARY KEY,
           role_id         INTEGER NOT NULL REFERENCES role(id) ON DELETE CASCADE,
           permission_id   INTEGER NOT NULL REFERENCES permission(id) ON DELETE CASCADE,
           CONSTRAINT uq_rp_role_perm UNIQUE (role_id, permission_id)
       )""",
)


def _seed_roles(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO role (name, code, description, is_admin) VALUES
                   ('观察者', 'viewer', '', FALSE),
                   ('交易员', 'trader', '', FALSE)"""
        )


def _perms_of(conn, role_code: str) -> set[str]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT p.code FROM permission p
               JOIN role_permission rp ON rp.permission_id = p.id
               JOIN role r ON r.id = rp.role_id
               WHERE r.code = %s""",
            (role_code,),
        )
        return {row[0] for row in cur.fetchall()}


def test_seeds_are_idempotent_and_grant_trader_only(pg_conn, monkeypatch):
    with pg_conn.cursor() as cur:
        for sql in _DDL:
            cur.execute(sql)
    _seed_roles(pg_conn)

    use_pg(monkeypatch, system_store, pg_conn)
    system_store.ensure_permission_seeds()
    system_store.ensure_permission_seeds()  # 幂等：不重复插入、不报错

    codes = {p["code"] for p in system_store.list_permissions()}
    assert {
        "menu:signals",
        "menu:alerts",
        "menu:screener",
        "menu:portfolio",
        "menu:review",
        "menu:data",
        "notify:manage",
        "alert:manage",
        "portfolio:manage",
    } <= codes

    # 每种 code 只有一行（幂等）
    with pg_conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM permission")
        assert cur.fetchone()[0] == 9

    viewer_perms = _perms_of(pg_conn, "viewer")
    trader_perms = _perms_of(pg_conn, "trader")
    assert viewer_perms == {"menu:signals", "menu:review", "menu:data"}
    assert {"menu:alerts", "alert:manage", "portfolio:manage"} <= trader_perms
    assert {"menu:signals", "menu:screener", "menu:review", "menu:data"} <= trader_perms
    assert "notify:manage" not in trader_perms and "notify:manage" not in viewer_perms


def test_seed_keeps_existing_grants_and_only_grants_existing_roles(
    pg_conn, monkeypatch
):
    with pg_conn.cursor() as cur:
        for sql in _DDL:
            cur.execute(sql)
    _seed_roles(pg_conn)
    # 预先存在一个清单外的权限与 viewer 授权：种子不得删除它
    with pg_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO permission (code, name, type) "
            "VALUES ('menu:kline', 'K线', 'menu')"
        )
        cur.execute(
            """INSERT INTO role_permission (role_id, permission_id)
               SELECT r.id, p.id FROM role r, permission p
               WHERE r.code = 'viewer' AND p.code = 'menu:kline'"""
        )

    use_pg(monkeypatch, system_store, pg_conn)
    system_store.ensure_permission_seeds()

    assert "menu:kline" in _perms_of(pg_conn, "viewer")
    assert _perms_of(pg_conn, "viewer") == {
        "menu:kline",
        "menu:signals",
        "menu:review",
        "menu:data",
    }
    # 不存在的角色不会被创建
    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM role WHERE code = 'admin'")
        assert cur.fetchone()[0] == 0


def test_seed_is_pg_down_safe(monkeypatch):
    def _boom():
        raise HTTPException(status_code=503, detail="数据库暂时不可用")

    monkeypatch.setattr(system_store, "_get_pg_conn", _boom)
    system_store.ensure_permission_seeds()  # 不抛异常


def test_require_perm_denies_without_code():
    deny = auth.require_perm("menu:signals")
    with pytest.raises(HTTPException) as exc:
        deny({"is_admin": False, "perms": []})
    assert exc.value.status_code == 403

    allow = auth.require_perm("menu:signals")
    assert allow({"is_admin": False, "perms": ["menu:signals"]}) == {
        "is_admin": False,
        "perms": ["menu:signals"],
    }
    # 管理员全放行
    assert allow({"is_admin": True, "perms": []}) == {"is_admin": True, "perms": []}


def test_seed_resyncs_drifted_serial_sequences(pg_conn, monkeypatch):
    """显式 id 导入把序列留在 1 时，种子仍能插入且第二次运行不变。"""
    with pg_conn.cursor() as cur:
        for sql in _DDL:
            cur.execute(sql)
    _seed_roles(pg_conn)
    with pg_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO permission (id, code, name, type) VALUES "
            "(1, 'menu:legacy1', '历史1', 'menu'), "
            "(2, 'menu:legacy2', '历史2', 'menu'), "
            "(3, 'menu:legacy3', '历史3', 'menu')"
        )
        # 模拟历史导入：显式 id 不推进序列
        cur.execute(
            "SELECT setval(pg_get_serial_sequence('permission', 'id'), 1, false)"
        )
        cur.execute(
            """INSERT INTO role_permission (id, role_id, permission_id)
               SELECT 1, r.id, p.id FROM role r, permission p
               WHERE r.code = 'viewer' AND p.code = 'menu:legacy1'"""
        )
        cur.execute(
            "SELECT setval(pg_get_serial_sequence('role_permission', 'id'), 1, false)"
        )

    use_pg(monkeypatch, system_store, pg_conn)
    system_store.ensure_permission_seeds()  # 不得主键冲突/回滚

    codes = {p["code"] for p in system_store.list_permissions()}
    assert {
        "menu:legacy1",
        "menu:legacy2",
        "menu:legacy3",
        "menu:signals",
        "menu:alerts",
        "menu:screener",
        "menu:portfolio",
        "menu:review",
        "menu:data",
        "notify:manage",
        "alert:manage",
        "portfolio:manage",
    } <= codes
    viewer_perms = _perms_of(pg_conn, "viewer")
    trader_perms = _perms_of(pg_conn, "trader")
    assert {"menu:signals", "menu:review", "menu:data", "menu:legacy1"} <= viewer_perms
    assert {"menu:alerts", "alert:manage", "portfolio:manage"} <= trader_perms

    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM permission")
        perm_count = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM role_permission")
        grant_count = cur.fetchone()[0]

    system_store.ensure_permission_seeds()  # 幂等：不新增行

    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM permission")
        assert cur.fetchone()[0] == perm_count
        cur.execute("SELECT count(*) FROM role_permission")
        assert cur.fetchone()[0] == grant_count


def test_seed_uses_column_default_not_owned_sequence(pg_conn, monkeypatch):
    """OWNED BY 被挂到诱饵序列时，仍按 id 列默认值校准真正的序列。

    真实库出现过：默认值是 ``..._id_seq1``，但 ``pg_get_serial_sequence``
    因 OWNED BY 归属返回 ``..._id_seq``；只校准后者仍会撞 ``..._pkey``。
    """
    with pg_conn.cursor() as cur:
        for sql in _DDL:
            cur.execute(sql)
    _seed_roles(pg_conn)
    with pg_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO permission (id, code, name, type) VALUES "
            "(1, 'menu:legacy1', '历史1', 'menu'), "
            "(2, 'menu:legacy2', '历史2', 'menu'), "
            "(3, 'menu:legacy3', '历史3', 'menu')"
        )
        cur.execute(
            """INSERT INTO role_permission (id, role_id, permission_id)
               SELECT 1, r.id, p.id FROM role r, permission p
               WHERE r.code = 'viewer' AND p.code = 'menu:legacy1'"""
        )
        # 把归属从默认序列上摘掉，挂到诱饵序列：pg_get_serial_sequence 此后
        # 指向诱饵，而 id 列的默认值仍走原序列。
        cur.execute("ALTER SEQUENCE permission_id_seq OWNED BY NONE")
        cur.execute("CREATE SEQUENCE permission_decoy_seq")
        cur.execute("ALTER SEQUENCE permission_decoy_seq OWNED BY permission.id")
        cur.execute("ALTER SEQUENCE role_permission_id_seq OWNED BY NONE")
        cur.execute("CREATE SEQUENCE role_permission_decoy_seq")
        cur.execute(
            "ALTER SEQUENCE role_permission_decoy_seq OWNED BY role_permission.id"
        )
        # 模拟历史导入：显式 id 不推进原序列（默认值实际使用的那个）。
        cur.execute("SELECT setval('permission_id_seq'::regclass, 1, false)")
        cur.execute(
            "SELECT setval('role_permission_id_seq'::regclass, 1, false)"
        )
        cur.execute("SELECT pg_get_serial_sequence('permission', 'id')")
        owned_permission = cur.fetchone()[0]
        cur.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'permission' AND column_name = 'id'"
        )
        default_permission = cur.fetchone()[0]
        assert owned_permission.endswith("permission_decoy_seq")
        assert "permission_id_seq" in default_permission

    use_pg(monkeypatch, system_store, pg_conn)
    system_store.ensure_permission_seeds()  # 按默认序列校准后成功插入

    codes = {p["code"] for p in system_store.list_permissions()}
    assert {
        "menu:signals",
        "menu:alerts",
        "menu:screener",
        "menu:portfolio",
        "menu:review",
        "menu:data",
        "notify:manage",
        "alert:manage",
        "portfolio:manage",
    } <= codes
    assert _perms_of(pg_conn, "viewer") == {
        "menu:legacy1",
        "menu:signals",
        "menu:review",
        "menu:data",
    }
    trader_perms = _perms_of(pg_conn, "trader")
    assert {
        "menu:signals",
        "menu:alerts",
        "menu:screener",
        "menu:portfolio",
        "menu:review",
        "menu:data",
        "alert:manage",
        "portfolio:manage",
    } <= trader_perms

    system_store.ensure_permission_seeds()  # 幂等
