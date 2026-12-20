# -*- coding: utf-8 -*-
"""成交量单位换算与截图格式化单元测试（离线）。"""

from __future__ import annotations

import pytest

from ChanAnalyse.Common.CEnum import AUTYPE, DATA_FIELD
from ChanAnalyse.DataAPI import AkshareAPI, MinuteAPI
from WebAPI.chan_watch import chart_renderer


def test_akshare_stock_vs_index_volume_scale():
    row = {
        "日期": "2026-12-18",
        "开盘": 11.1,
        "最高": 11.5,
        "最低": 11.0,
        "收盘": 11.42,
        "成交量": 317189,
        "成交额": 361682413.0,
        "换手率": 4.1,
    }
    stock_item = AkshareAPI.create_item_dict(row, AUTYPE.QFQ, volume_scale=100)
    index_item = AkshareAPI.create_item_dict(row, AUTYPE.QFQ, volume_scale=1)

    assert stock_item[DATA_FIELD.FIELD_VOLUME] == 31718900.0
    assert index_item[DATA_FIELD.FIELD_VOLUME] == 317189.0


def test_minute_api_scales_hands_to_shares():
    row = {
        "时间": "2026-12-18 14:55:00",
        "开盘": 11.4,
        "最高": 11.45,
        "最低": 11.38,
        "收盘": 11.42,
        "成交量": 1234,
        "成交额": 1409000.0,
    }
    item = MinuteAPI._create_item_dict(row)

    assert item[DATA_FIELD.FIELD_VOLUME] == 123400.0


@pytest.mark.parametrize(
    ("hands", "expected"),
    [
        (0, "0手"),
        (6893, "6893手"),
        (145080, "14.5万手"),
        (400000, "40万手"),
        (423009350, "4.23亿手"),
    ],
)
def test_chart_renderer_format_volume_hands(hands, expected):
    assert chart_renderer._format_volume_hands(hands) == expected
