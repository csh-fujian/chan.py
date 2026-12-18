"""测试共享夹具与 PG 辅助。

- ``pg_conn``：需要 ``TEST_PG_DSN``，未设置时跳过。连接后创建随机 schema
  ``test_<uuid4 hex>`` 并把连接的 search_path 指过去；测试结束 ``DROP SCHEMA
  ... CASCADE``。只操作随机 schema，不触碰 ``public``。
- ``use_pg(monkeypatch, module, conn)``：把 ``module._get_pg_conn`` 换成指向
  测试 schema 的连接工厂，使被测 store 的惰性 DDL 建在测试 schema 里。
"""

from __future__ import annotations

import os
import uuid

import pytest

# psycopg2 连接不可挂自定义属性，且 conn.dsn 会把密码掩码为 xxx；
# 用旁表记录夹具连接的原始 DSN 与 schema，供 use_pg 重连使用。
_PG_META: dict[int, dict] = {}


@pytest.fixture
def pg_conn():
    """连接到随机测试 schema 的 psycopg2 连接（teardown 删除该 schema）。"""
    dsn = os.environ.get("TEST_PG_DSN")
    if not dsn:
        pytest.skip("需要 TEST_PG_DSN")

    import psycopg2
    from psycopg2 import sql

    schema = f"test_{uuid.uuid4().hex}"
    # 连接阶段就带上 search_path：被测 store 每次操作新建连接（并在 finally
    # 里 close），带上 options 的重连仍指向同一测试 schema。
    conn = psycopg2.connect(dsn, options=f"-c search_path={schema}")
    meta = {"dsn": dsn, "schema": schema, "spawned": []}
    _PG_META[id(conn)] = meta
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(schema))
            )
        yield conn
    finally:
        _PG_META.pop(id(conn), None)
        for extra in meta["spawned"]:
            extra.close()
        conn.close()
        # 夹具连接可能已被被测代码关闭，用独立连接清理 schema。
        admin = psycopg2.connect(dsn)
        try:
            admin.autocommit = True
            with admin.cursor() as cur:
                cur.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                        sql.Identifier(schema)
                    )
                )
        finally:
            admin.close()


@pytest.fixture(autouse=True)
def _disable_lan_remote_env(monkeypatch):
    """测试默认不继承终端里的 LAN 远程配置，避免误写远端 Mac 库。"""
    for name in ("CHAN_DUCKDB_REMOTE_URL", "CHAN_LAN_TOKEN", "CHAN_LAN_MODE"):
        monkeypatch.delenv(name, raising=False)


def use_pg(monkeypatch, module, conn):
    """把 ``module._get_pg_conn`` 替换为返回测试 schema 连接的工厂。

    被测 store 普遍在 ``finally`` 里 ``conn.close()``，若直接把 ``conn``
    交给它们，夹具连接会被关闭、后续断言无法再用。因此这里每次返回一条
    指向同一测试 schema 的新连接（与生产"每个操作一条连接"一致），由夹具
    在 teardown 统一回收。

    只接受 ``pg_conn`` 夹具创建的连接：普通连接的 search_path 是
    ``"$user", public``，其 DDL 会静默写进 public；且 psycopg2 的
    ``conn.dsn`` 会掩码密码，无法可靠重连。
    """
    import psycopg2

    meta = _PG_META.get(id(conn))
    if meta is None:
        raise RuntimeError("use_pg 需要 pg_conn 夹具创建的连接")
    dsn = meta["dsn"]
    schema = meta["schema"]

    def _get_pg_conn():
        new_conn = psycopg2.connect(dsn, options=f"-c search_path={schema}")
        meta["spawned"].append(new_conn)
        return new_conn

    monkeypatch.setattr(module, "_get_pg_conn", _get_pg_conn)
    return conn
