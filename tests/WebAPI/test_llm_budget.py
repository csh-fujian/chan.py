"""预算闸门、配置容错与月度汇总（离线 + 可选 PG）。

PG 用例需要 ``TEST_PG_DSN``；每个用例在随机 schema 中建 ``llm_usage``。
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

import psycopg2
import pytest

from tests.conftest import use_pg
from WebAPI import config, llm_usage_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")


# ---------------------------------------------------------------- 配置容错


def test_config_float_parsers_are_tolerant(monkeypatch):
    monkeypatch.setenv("LLM_MONTHLY_BUDGET", "abc")
    monkeypatch.setenv("LLM_PRICE_INPUT_PER_1K", "-1")
    monkeypatch.setenv("LLM_PRICE_OUTPUT_PER_1K", "3.5")

    parsed = config.get_llm_usage_config()

    assert parsed == {
        "monthly_budget": 0.0,
        "price_input_per_1k": 0.0,
        "price_output_per_1k": 3.5,
    }


def test_config_float_parsers_default_to_zero_when_unset(monkeypatch):
    for name in (
        "LLM_MONTHLY_BUDGET",
        "LLM_PRICE_INPUT_PER_1K",
        "LLM_PRICE_OUTPUT_PER_1K",
    ):
        monkeypatch.delenv(name, raising=False)

    assert config.get_llm_usage_config() == {
        "monthly_budget": 0.0,
        "price_input_per_1k": 0.0,
        "price_output_per_1k": 0.0,
    }


@pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-inf", "Infinity"])
def test_config_rejects_non_finite_values(monkeypatch, raw):
    monkeypatch.setenv("LLM_MONTHLY_BUDGET", raw)
    monkeypatch.setenv("LLM_PRICE_INPUT_PER_1K", raw)
    monkeypatch.setenv("LLM_PRICE_OUTPUT_PER_1K", raw)

    assert config.get_llm_usage_config() == {
        "monthly_budget": 0.0,
        "price_input_per_1k": 0.0,
        "price_output_per_1k": 0.0,
    }


# ---------------------------------------------------------------- 预算


def test_budget_zero_never_exceeded_and_skips_pg(monkeypatch):
    monkeypatch.delenv("LLM_MONTHLY_BUDGET", raising=False)
    monkeypatch.setattr(
        llm_usage_store,
        "month_cost",
        lambda month="": pytest.fail("预算为 0 时不应查询 PG"),
    )

    assert llm_usage_store.budget_exceeded() is False


def test_budget_exceeded_compares_month_cost(monkeypatch):
    monkeypatch.setenv("LLM_MONTHLY_BUDGET", "10")
    monkeypatch.setattr(llm_usage_store, "month_cost", lambda month="": 10.0)
    assert llm_usage_store.budget_exceeded() is True

    monkeypatch.setattr(llm_usage_store, "month_cost", lambda month="": 9.99)
    assert llm_usage_store.budget_exceeded() is False


def test_budget_probe_failure_is_silent(monkeypatch):
    monkeypatch.setenv("LLM_MONTHLY_BUDGET", "10")

    def boom(month=""):
        raise RuntimeError("db down")

    monkeypatch.setattr(llm_usage_store, "month_cost", boom)

    assert llm_usage_store.budget_exceeded() is False


# ---------------------------------------------------------------- 无 PG 静默


def test_store_is_silent_without_pg(monkeypatch):
    monkeypatch.setattr(llm_usage_store, "_get_pg_conn", lambda: None)

    assert llm_usage_store.record("qa", "p", "m", 1, 2, 3, 0.1) is None
    assert llm_usage_store.month_cost("2026-01") == 0.0
    assert llm_usage_store.list_usage("2026-01") == []
    assert llm_usage_store.month_summary("2026-01") == {
        "total_cost": 0.0,
        "total_calls": 0,
        "by_scene": [],
        "by_model": [],
    }
    assert llm_usage_store.is_available() is False


def test_malformed_dsn_is_silent(monkeypatch):
    """DSN 非法（psycopg2.ProgrammingError，非 OperationalError）也不得抛到路由。"""
    monkeypatch.setattr(llm_usage_store, "PG_DSN", "not-a-valid-dsn")
    monkeypatch.setattr(llm_usage_store, "_pg_down", False)

    assert llm_usage_store.is_available() is False
    assert llm_usage_store.record("qa", "p", "m", 1, 2, 3, 0.1) is None
    assert llm_usage_store.list_usage("2026-01") == []
    assert llm_usage_store.month_summary("2026-01") == {
        "total_cost": 0.0,
        "total_calls": 0,
        "by_scene": [],
        "by_model": [],
    }
    assert llm_usage_store.month_cost("2026-01") == 0.0


def test_month_overflow_raises_domain_error_and_reads_degrade(monkeypatch):
    """9999-12 的次月初溢出 10000 年：边界抛 ValueError，读取接口降级为空/0。"""
    # 读取接口先算边界，越界时不触 PG 即返回空值，绝不把异常抛给路由。
    monkeypatch.setattr(
        llm_usage_store,
        "_connect_with_tables",
        lambda: pytest.fail("越界月份不应触 PG"),
    )
    with pytest.raises(ValueError, match="月份超出支持范围"):
        llm_usage_store._month_bounds("9999-12")

    assert llm_usage_store.list_usage("9999-12") == []
    assert llm_usage_store.month_summary("9999-12") == {
        "total_cost": 0.0,
        "total_calls": 0,
        "by_scene": [],
        "by_model": [],
    }
    assert llm_usage_store.month_cost("9999-12") == 0.0


def test_current_month_and_bounds_are_deterministic(monkeypatch):
    key, start, end = llm_usage_store._month_bounds("2026-12")
    assert key == "2026-12"
    # 起止为应用本地时区的 aware datetime（不是裸日期字符串）。
    assert start.tzinfo is not None and end.tzinfo is not None
    assert (start.year, start.month, start.day) == (2026, 12, 1)
    assert (end.year, end.month, end.day) == (2027, 1, 1)
    assert end - start == timedelta(days=31)

    key, start, end = llm_usage_store._month_bounds("2026-01")
    assert key == "2026-01"
    assert (start.year, start.month, start.day) == (2026, 1, 1)
    assert (end.year, end.month, end.day) == (2026, 2, 1)

    # 非法/空月份回退当前本地月。
    assert llm_usage_store._month_bounds("nope")[0] == datetime.now().strftime("%Y-%m")


# ---------------------------------------------------------------- PG


pg_only = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


@pytest.fixture
def usage_pg(pg_conn, monkeypatch):
    use_pg(monkeypatch, llm_usage_store, pg_conn)
    return pg_conn


def _insert(conn, scene, provider, model, prompt, completion, cost, created_at):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO llm_usage
                (scene, provider, model, prompt_tokens, completion_tokens,
                 latency_ms, cost, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (scene, provider, model, prompt, completion, 10, cost, created_at),
        )


@pg_only
def test_month_boundary_uses_local_aware_bounds_with_utc_session(pg_conn, monkeypatch):
    """会话时区为 UTC、应用本地时区非 UTC 时，边界仍按本地月份切分。"""
    local_tz = datetime.now().astimezone().tzinfo
    start = datetime(2026, 2, 1, tzinfo=local_tz)
    if start.utcoffset() == timedelta(0):
        pytest.skip("本地时区为 UTC，无法构造会话时区与本地不同的边界用例")

    with pg_conn.cursor() as cur:
        cur.execute("SELECT current_schema()")
        schema = cur.fetchone()[0]

    def factory():
        return psycopg2.connect(
            TEST_PG_DSN,
            options=f"-c search_path={schema} -c TimeZone=UTC",
        )

    monkeypatch.setattr(llm_usage_store, "_get_pg_conn", factory)
    monkeypatch.setattr(llm_usage_store, "_pg_down", False)
    llm_usage_store.ensure_tables()

    before = start - timedelta(minutes=1)  # 本地 1 月末
    after = start + timedelta(minutes=1)  # 本地 2 月初
    conn = factory()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TIME ZONE 'UTC'")
            for amount, created_at in ((1.0, before), (2.0, after)):
                cur.execute(
                    """
                    INSERT INTO llm_usage (scene, provider, model, cost, created_at)
                    VALUES ('qa', 'p', 'm', %s, %s)
                    """,
                    (amount, created_at),
                )
        conn.commit()
    finally:
        conn.close()

    assert llm_usage_store.month_cost("2026-01") == pytest.approx(1.0)
    assert llm_usage_store.month_cost("2026-02") == pytest.approx(2.0)
    assert [
        item["scene"] for item in llm_usage_store.list_usage(month="2026-02")
    ] == ["qa"]
    summary = llm_usage_store.month_summary("2026-02")
    assert summary["total_calls"] == 1
    assert summary["total_cost"] == pytest.approx(2.0)


@pg_only
def test_record_roundtrip_and_list(usage_pg):
    record = llm_usage_store.record(
        scene="qa",
        provider="preset-a",
        model="m-1",
        prompt_tokens=100,
        completion_tokens=50,
        latency_ms=120,
        cost=0.3,
    )

    assert record is not None
    assert record["scene"] == "qa"
    assert record["provider"] == "preset-a"
    assert record["model"] == "m-1"
    assert record["prompt_tokens"] == 100
    assert record["completion_tokens"] == 50
    assert record["latency_ms"] == 120
    assert record["cost"] == pytest.approx(0.3)
    assert isinstance(record["created_at"], int)

    items = llm_usage_store.list_usage(limit=10)
    assert len(items) == 1
    assert items[0]["id"] == record["id"]


@pg_only
def test_record_tolerates_none_tokens(usage_pg):
    record = llm_usage_store.record(
        scene="test",
        provider="preset-a",
        model="m-1",
        prompt_tokens=None,
        completion_tokens=None,
        latency_ms=5,
        cost=None,
    )

    assert record is not None
    assert record["prompt_tokens"] is None
    assert record["completion_tokens"] is None
    assert record["cost"] is None

    summary = llm_usage_store.month_summary()
    assert summary["total_calls"] == 1
    assert summary["total_cost"] == 0.0


@pg_only
def test_month_summary_groups_by_scene_and_model(usage_pg):
    llm_usage_store.record("qa", "preset-a", "m-1", 100, 50, 10, 0.1)
    llm_usage_store.record("qa", "preset-a", "m-1", 10, 5, 10, 0.2)
    llm_usage_store.record("review", "preset-b", "m-2", 0, 0, 10, 0.4)

    summary = llm_usage_store.month_summary()

    assert summary["total_calls"] == 3
    assert summary["total_cost"] == pytest.approx(0.7)

    by_scene = {row["scene"]: row for row in summary["by_scene"]}
    assert set(by_scene) == {"qa", "review"}
    assert by_scene["qa"]["calls"] == 2
    assert by_scene["qa"]["cost"] == pytest.approx(0.3)
    assert by_scene["qa"]["prompt_tokens"] == 110
    assert by_scene["qa"]["completion_tokens"] == 55
    assert by_scene["review"]["calls"] == 1
    assert by_scene["review"]["cost"] == pytest.approx(0.4)

    by_model = {(row["provider"], row["model"]): row for row in summary["by_model"]}
    assert by_model[("preset-a", "m-1")]["calls"] == 2
    assert by_model[("preset-a", "m-1")]["cost"] == pytest.approx(0.3)
    assert by_model[("preset-b", "m-2")]["calls"] == 1


@pg_only
def test_month_cost_and_list_filters(usage_pg):
    llm_usage_store.ensure_tables()
    _insert(usage_pg, "qa", "p", "m", 1, 1, 1.0, "2026-01-15T12:00:00")
    _insert(usage_pg, "review", "p", "m", 1, 1, 2.0, "2026-01-16T12:00:00")
    _insert(usage_pg, "qa", "p", "m", 1, 1, 4.0, "2026-02-15T12:00:00")

    assert llm_usage_store.month_cost("2026-01") == pytest.approx(3.0)
    assert llm_usage_store.month_cost("2026-02") == pytest.approx(4.0)

    items = llm_usage_store.list_usage(month="2026-01")
    assert {item["scene"] for item in items} == {"qa", "review"}
    # created_at 倒序
    assert [item["scene"] for item in items] == ["review", "qa"]

    assert [
        item["scene"] for item in llm_usage_store.list_usage(month="2026-01", scene="review")
    ] == ["review"]
    assert llm_usage_store.list_usage(month="2026-01", scene="missing") == []
    assert len(llm_usage_store.list_usage(month="2026-01", limit=1)) == 1


@pg_only
def test_budget_exceeded_with_pg(usage_pg, monkeypatch):
    monkeypatch.setenv("LLM_MONTHLY_BUDGET", "0.5")
    llm_usage_store.record("qa", "p", "m", 1, 1, 1, 0.6)

    assert llm_usage_store.budget_exceeded() is True
    assert llm_usage_store.is_available() is True
