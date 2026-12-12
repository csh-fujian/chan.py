# -*- coding: utf-8 -*-
"""`query_signal_outcome` 工具契约：格式化、失败开放与四张注册表。

全部用假 PG 连接，不连真实数据库。
"""

from __future__ import annotations

from WebAPI.agents import registry, runner
from WebAPI.agents.tools import signal_outcome as tool
from WebAPI.signals import signal_store


class _FakeCursor:
    """按顺序返回预设行的游标；记录执行过的 SQL 与参数。"""

    def __init__(self, results: list):
        self._results = list(results)
        self.queries: list[tuple[str, object]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql: str, params=None) -> None:
        self.queries.append((sql, params))

    def fetchone(self):
        if not self._results:
            raise AssertionError("fetchone 次数超出预设")
        return self._results.pop(0)


class _FakeConn:
    def __init__(self, cursor: _FakeCursor):
        self._cursor = cursor
        self.closed = False

    def cursor(self):
        return self._cursor

    def close(self):
        self.closed = True


def _patch_pg(monkeypatch, row=None, available: bool = True) -> _FakeCursor | None:
    """把 signal_store 的连接换成假连接（跳过惰性 DDL）。"""
    monkeypatch.setattr(signal_store, "_ensure_tables", lambda: None)
    if not available:
        monkeypatch.setattr(signal_store, "_get_pg_conn", lambda: None)
        return None
    cursor = _FakeCursor([("signal_outcome",), row])
    conn = _FakeConn(cursor)
    monkeypatch.setattr(signal_store, "_get_pg_conn", lambda: conn)
    return cursor


def _summary_row(
    *,
    samples=100,
    with_return=80,
    win_rate=0.6,
    avg_return=1.2,
    avg_excess=0.42,
    stop_hits=10,
    stop_known=80,
    target_hits=20,
    target_known=80,
):
    return (
        samples,
        with_return,
        win_rate,
        avg_return,
        avg_excess,
        stop_hits,
        stop_known,
        target_hits,
        target_known,
    )


def test_tool_returns_win_rate_and_excess_for_kind(monkeypatch):
    cursor = _patch_pg(monkeypatch, _summary_row())

    text = tool.query_signal_outcome("bsp", "2B", 5)

    assert "样本数：100" in text
    assert "胜率：60.00%" in text
    assert "平均超额：+0.42%" in text
    assert "止损命中率：12.50%" in text
    assert "止盈命中率：25.00%" in text
    assert "T+5" in text
    assert "不构成投资建议" in text
    # SQL 语义：只统计 status='ok'，并按 horizon 过滤
    assert cursor is not None
    sql, params = cursor.queries[-1]
    assert "o.status = 'ok'" in sql
    assert "o.horizon = %s" in sql
    # 标签 2B 必须翻译成 bsp_index 原始枚举 '2' + 买向，而不是用 '2B' 精确匹配
    assert "e.type = ANY(%s)" in sql
    assert params == [5, "bsp", ["2"], "buy"]

    # 合并标签 3S → 两个原始枚举 + 卖出方向（直接按 '3S' 查必然 0 行）
    cursor = _patch_pg(monkeypatch, _summary_row())
    text = tool.query_signal_outcome("bsp", "3S", 3)
    assert "T+3" in text
    assert "类型=3S" in text
    assert cursor is not None
    assert cursor.queries[-1][1] == [3, "bsp", ["3a", "3b"], "sell"]


def test_tool_returns_no_data_message_when_empty(monkeypatch):
    # 样本数为 0
    _patch_pg(monkeypatch, _summary_row(samples=0, with_return=0, win_rate=None))
    text = tool.query_signal_outcome("bsp", None, 5)
    assert "暂无历史统计数据" in text
    assert "不构成投资建议" in text

    # PG 不可用（失败开放，不抛异常）
    _patch_pg(monkeypatch, available=False)
    text = tool.query_signal_outcome("pattern", None, 3)
    assert "暂无历史统计数据" in text
    assert "不构成投资建议" in text

    # kind 非字符串也不能抛 AttributeError
    text = tool.query_signal_outcome(None, None, 5)  # type: ignore[arg-type]
    assert "请提供信号类型" in text
    assert "不构成投资建议" in text


def test_tool_result_within_8000_chars(monkeypatch):
    _patch_pg(monkeypatch, _summary_row())

    # 超长 bsp_type 会被回显，必须截断且保留免责声明
    text = tool.query_signal_outcome("bsp", "B" * 9000, 5)

    assert len(text) <= 8000
    assert "不构成投资建议" in text
    assert not text.rstrip().endswith("推荐买入")


def test_tool_registered_in_specs_and_funcs():
    name = "query_signal_outcome"

    spec = registry.TOOL_SPECS[name]
    assert spec["function"]["name"] == name
    assert spec["function"]["parameters"]["required"] == ["kind"]
    assert "user_role" not in spec["function"]["parameters"]["properties"]

    assert runner.TOOL_FUNCS[name] is tool.query_signal_outcome
    assert registry.TOOL_MIN_ROLE.get(name) == "viewer"
    assert name in registry.AGENTS["market"].tools
    assert name in registry.AGENTS["structure"].tools
