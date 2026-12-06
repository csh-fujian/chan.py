"""环境变量容错解析：非法值回退默认，导入期不崩溃。"""

from __future__ import annotations

import pytest

from WebAPI.data import base, manager
from WebAPI.data.providers import akshare_ext


def test_env_float_falls_back_on_invalid(monkeypatch):
    monkeypatch.setenv("DATA_TEST_BAD_FLOAT", "not-a-number")
    monkeypatch.setenv("DATA_TEST_BLANK_FLOAT", "")

    assert base.env_float("DATA_TEST_BAD_FLOAT", 5.0) == 5.0
    assert base.env_float("DATA_TEST_BLANK_FLOAT", 2.5) == 2.5
    assert base.env_float("DATA_TEST_MISSING", 1.25) == 1.25
    assert base.env_float("DATA_TEST_BAD_FLOAT", 7) == 7.0


def test_env_float_rejects_nonfinite_and_negative(monkeypatch):
    monkeypatch.setenv("DATA_TEST_NAN", "nan")
    monkeypatch.setenv("DATA_TEST_INF", "inf")
    monkeypatch.setenv("DATA_TEST_NEGATIVE", "-0.5")
    monkeypatch.setenv("DATA_TEST_ZERO_VALUE", "0")

    assert base.env_float("DATA_TEST_NAN", 5.0) == 5.0
    assert base.env_float("DATA_TEST_INF", 5.0) == 5.0
    assert base.env_float("DATA_TEST_NEGATIVE", 5.0) == 5.0
    assert base.env_float("DATA_TEST_ZERO_VALUE", 5.0) == 0.0


def test_env_int_falls_back_on_invalid(monkeypatch):
    monkeypatch.setenv("DATA_TEST_BAD_INT", "3.5")
    monkeypatch.setenv("DATA_TEST_TEXT_INT", "abc")
    monkeypatch.setenv("DATA_TEST_OK_INT", "4")

    assert base.env_int("DATA_TEST_BAD_INT", 3) == 3
    assert base.env_int("DATA_TEST_TEXT_INT", 9) == 9
    assert base.env_int("DATA_TEST_OK_INT", 3) == 4


def test_env_int_rejects_negative(monkeypatch):
    monkeypatch.setenv("DATA_TEST_NEGATIVE_INT", "-2")

    assert base.env_int("DATA_TEST_NEGATIVE_INT", 3) == 3


def test_provider_error_counts_for_breaker_flag():
    assert base.ProviderError("boom").counts_for_breaker is True
    assert (
        base.ProviderError("no quote", counts_for_breaker=False).counts_for_breaker
        is False
    )


def test_manager_constants_are_sane_types():
    assert isinstance(manager.DATA_QUOTE_CACHE_SECONDS, float)
    assert isinstance(manager.DATA_BREAKER_FAILURES, int)
    assert manager.DATA_BREAKER_FAILURES >= 1
    assert isinstance(manager.DATA_BREAKER_SECONDS, float)
    assert manager.DATA_BREAKER_SECONDS >= 0


# ---- HK_US_QUOTE_ENABLED 的总开关解析（akshare_ext._env_flag）----


@pytest.mark.parametrize("value", ["0", "false", "off", "no", " OFF ", "No"])
def test_env_flag_disables_on_explicit_off_values(monkeypatch, value):
    monkeypatch.setenv("DATA_TEST_FLAG", value)

    assert akshare_ext._env_flag("DATA_TEST_FLAG", True) is False


@pytest.mark.parametrize("value", ["1", "true", "", "yes", "anything"])
def test_env_flag_enables_otherwise(monkeypatch, value):
    monkeypatch.setenv("DATA_TEST_FLAG", value)

    assert akshare_ext._env_flag("DATA_TEST_FLAG", True) is True
    assert akshare_ext._env_flag("DATA_TEST_FLAG", False) is True


def test_env_flag_uses_default_when_unset(monkeypatch):
    monkeypatch.delenv("DATA_TEST_FLAG", raising=False)

    assert akshare_ext._env_flag("DATA_TEST_FLAG", True) is True
    assert akshare_ext._env_flag("DATA_TEST_FLAG", False) is False

