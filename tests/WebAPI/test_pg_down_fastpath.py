"""PG 故障熔断：连接失败后 30 秒内不再重试（三个 store 同口径）。"""

from __future__ import annotations

import psycopg2
import pytest

from WebAPI import llm_usage_store
from WebAPI.portfolio import portfolio_store
from WebAPI.review import review_store

MODULES = [portfolio_store, review_store, llm_usage_store]


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_connect_failure_short_circuits_for_30_seconds(monkeypatch, module):
    monkeypatch.setattr(module, "PG_DSN", "postgresql://configured/db")
    monkeypatch.setattr(module, "_pg_down", False)
    monkeypatch.setattr(module, "_pg_down_until", 0.0)

    attempts: list[int] = []

    def _boom(*_args, **_kwargs):
        attempts.append(1)
        raise psycopg2.OperationalError("connection refused")

    monkeypatch.setattr(module.psycopg2, "connect", _boom)

    assert module._get_pg_conn() is None
    assert module._get_pg_conn() is None
    assert module._get_pg_conn() is None

    # 只有第一次真正尝试连接；后续在熔断窗口内直接返回 None。
    assert len(attempts) == 1
    assert module._pg_down_until > 0
