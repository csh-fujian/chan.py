"""use_pg 的 schema 隔离性测试。"""

import os

import psycopg2
import pytest

from tests.conftest import use_pg
from WebAPI import pattern_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def _current_schema(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT current_schema()")
        return cur.fetchone()[0]


def test_use_pg_spawns_connections_in_test_schema(pg_conn, monkeypatch):
    schema = _current_schema(pg_conn)
    use_pg(monkeypatch, pattern_store, pg_conn)

    conn = pattern_store._get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW search_path")
            assert cur.fetchone()[0] == schema
            cur.execute("CREATE TABLE probe (id integer)")
        conn.commit()
    finally:
        conn.close()

    with pg_conn.cursor() as cur:
        cur.execute("SELECT schemaname FROM pg_tables WHERE tablename = 'probe'")
        assert cur.fetchall() == [(schema,)]


def test_use_pg_rejects_connection_not_from_fixture(monkeypatch):
    conn = psycopg2.connect(TEST_PG_DSN)
    try:
        with pytest.raises(RuntimeError, match="pg_conn"):
            use_pg(monkeypatch, pattern_store, conn)
    finally:
        conn.close()
