"""system_store.list_user_ids_with_min_role：viewer < trader < admin，管理员恒含。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI import system_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")

_ROLE_DDL = """
CREATE TABLE role (
    id          SERIAL PRIMARY KEY,
    name        VARCHAR NOT NULL,
    code        VARCHAR NOT NULL UNIQUE,
    description VARCHAR NOT NULL DEFAULT '',
    is_admin    BOOLEAN NOT NULL DEFAULT FALSE
)
"""

_USER_DDL = """
CREATE TABLE app_user (
    id            SERIAL PRIMARY KEY,
    username      VARCHAR NOT NULL UNIQUE,
    password_hash VARCHAR NOT NULL,
    display_name  VARCHAR NOT NULL DEFAULT '',
    role_id       INTEGER NOT NULL REFERENCES role(id),
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""

_SEED = """
INSERT INTO role (name, code, is_admin) VALUES
    ('管理员', 'admin', TRUE),
    ('交易员', 'trader', FALSE),
    ('查看者', 'viewer', FALSE),
    ('审计', 'auditor', TRUE);

INSERT INTO app_user (username, password_hash, role_id, enabled) VALUES
    ('admin1', 'x', (SELECT id FROM role WHERE code = 'admin'), TRUE),
    ('trader1', 'x', (SELECT id FROM role WHERE code = 'trader'), TRUE),
    ('viewer1', 'x', (SELECT id FROM role WHERE code = 'viewer'), TRUE),
    ('auditor1', 'x', (SELECT id FROM role WHERE code = 'auditor'), TRUE),
    ('trader2', 'x', (SELECT id FROM role WHERE code = 'trader'), FALSE)
"""


@pytest.fixture
def users(pg_conn, monkeypatch):
    use_pg(monkeypatch, system_store, pg_conn)
    with pg_conn.cursor() as cur:
        cur.execute(_ROLE_DDL)
        cur.execute(_USER_DDL)
        cur.execute(_SEED)
    return pg_conn


def test_viewer_includes_all_enabled_users(users):
    assert system_store.list_user_ids_with_min_role("viewer") == [1, 2, 3, 4]


def test_trader_includes_trader_and_admin(users):
    assert system_store.list_user_ids_with_min_role("trader") == [1, 2, 4]


def test_admin_includes_is_admin_roles(users):
    assert system_store.list_user_ids_with_min_role("admin") == [1, 4]


def test_unknown_min_role_defaults_to_viewer(users):
    assert system_store.list_user_ids_with_min_role("bogus") == [1, 2, 3, 4]
