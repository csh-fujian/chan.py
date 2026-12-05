"""kl_reader 降级契约：不可用/无数据返回空，不抛出。"""

from __future__ import annotations

from WebAPI.signals import kl_reader


def test_daily_bars_unknown_code_returns_empty():
    assert kl_reader.daily_bars("__no_such_code__") == []


def test_daily_bars_never_raises_for_bad_filters():
    assert kl_reader.daily_bars("sz.000001", start="not-a-date") == []


def test_latest_daily_bar_date_is_date_or_none():
    value = kl_reader.latest_daily_bar_date()
    assert value is None or (
        isinstance(value, str) and len(value) == 10 and value[4] == "-"
    )
