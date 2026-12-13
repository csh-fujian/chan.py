# -*- coding: utf-8 -*-
"""``mairui_fields`` 单元测试：三处格式分歧的归一（Task 2.0 §2.3 / §2.5）。

全部是纯函数，不触网、不建库。
"""

from __future__ import annotations

import pytest

from ChanAnalyse.DataAPI.mairui_fields import (
    int_or_none,
    normalize_stock_code,
    now_beijing_iso,
    num_or_none,
    today_beijing,
    trade_date_of,
)


# ---------------------------------------------------------------- 时间戳
@pytest.mark.parametrize(
    "raw, expected",
    [
        # /hibk/*、/hizj/*：日期与时刻之间没有空格（实测 576 条全是这形态）
        ("2026-12-1115:39:57", "2026-12-11"),
        # /hsrl/ssjy/all/：有空格
        ("2026-12-11 15:00:00", "2026-12-11"),
        # /hsstock/history/transaction/：纯日期
        ("2026-12-11", "2026-12-11"),
        ("  2026-12-11  ", "2026-12-11"),
    ],
)
def test_trade_date_of_handles_all_three_formats(raw, expected):
    assert trade_date_of(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "not-a-date", "2026/12/11"])
def test_trade_date_of_returns_none_when_unparseable(raw):
    assert trade_date_of(raw) is None


# ---------------------------------------------------------------- 代码归一
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("000001.SZ", "sz.000001"),
        ("600519.SH", "sh.600519"),
        ("920113.BJ", "bj.920113"),
        # 2024 年前的股池形态（实测 sz000010 / sz000045）
        ("sz000010", "sz.000010"),
        ("sh600519", "sh.600519"),
        ("bj920113", "bj.920113"),
        # 已是项目格式：原样返回
        ("sz.000001", "sz.000001"),
        # 近期股池的纯 6 位：按号段推断
        ("000721", "sz.000721"),
        ("301287", "sz.301287"),
        ("688825", "sh.688825"),
        ("600519", "sh.600519"),
        ("920113", "bj.920113"),
    ],
)
def test_normalize_stock_code(raw, expected):
    assert normalize_stock_code(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        # 号段不在 A 股现行范围内：不猜交易所
        "500001",
        "110001",
        "abc",
        "00001",
        "0000001",
    ],
)
def test_normalize_stock_code_rejects_unknown(raw):
    assert normalize_stock_code(raw) is None


# ---------------------------------------------------------------- 数值
@pytest.mark.parametrize(
    "raw, expected",
    [
        (1, 1.0),
        ("2.5", 2.5),
        # 实测 /higg/* 的 hsl/cje/lczj 恒为 0 —— 0 是合法值，照实返回
        (0, 0.0),
        ("0", 0.0),
    ],
)
def test_num_or_none_keeps_zero(raw, expected):
    assert num_or_none(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "  ", "abc", [], {}])
def test_num_or_none_returns_none_when_missing(raw):
    assert num_or_none(raw) is None


@pytest.mark.parametrize(
    "raw, expected",
    [(5, 5), ("5", 5), ("5.9", 5), (0, 0)],
)
def test_int_or_none(raw, expected):
    assert int_or_none(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "abc"])
def test_int_or_none_returns_none_when_missing(raw):
    assert int_or_none(raw) is None


# ---------------------------------------------------------------- 时钟口径
def test_now_beijing_iso_carries_beijing_offset():
    """``collected_at`` 统一带 ``+08:00`` 偏移（各表跨表对账不用猜时区）。"""
    text = now_beijing_iso()

    assert text.endswith("+08:00")
    # 秒级 ISO：YYYY-MM-DDTHH:MM:SS+08:00
    assert len(text) == 25


def test_today_beijing_matches_now_beijing_iso_date():
    """「最近交易日」回退用的日期与北京时间一致（不随主机时区漂移）。"""
    assert today_beijing().isoformat() == now_beijing_iso()[:10]
