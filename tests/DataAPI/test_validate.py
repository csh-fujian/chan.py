"""数据校验拒绝用例：IngestUtil.validate 与 CKLine_Unit.check。

全部用例只在内存 DataFrame / dict 上运行：不触网、不连 PG、不写库。断言
按实现的实际返回约定：``validate(df) -> (valid_df, rejected_count, warnings)``，
拒绝行从 ``valid_df`` 中剔除并计入 ``rejected_count``；``CKLine_Unit`` 遇到
非法 OHLC 抛 ``CChanException(KL_DATA_INVALID)``。
"""

from __future__ import annotations

import pandas as pd
import pytest

from ChanAnalyse.Common.CEnum import DATA_FIELD
from ChanAnalyse.Common.ChanException import CChanException, ErrCode
from ChanAnalyse.Common.CTime import CTime
from ChanAnalyse.DataAPI.IngestUtil import validate
from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit


def _bar(
    time_key: str,
    open_price: float = 10.0,
    high: float = 11.0,
    low: float = 9.0,
    close: float = 10.5,
) -> dict:
    """构造一行合法 K 线，测试按需覆盖其中的非法字段。"""
    return {
        "code": "sz.000001",
        "kl_type": "K_DAY",
        "autype": "QFQ",
        "time_key": time_key,
        "open": open_price,
        "high": high,
        "low": low,
        "close": close,
    }


def test_validate_rejects_non_positive_price():
    """价格全为 0（str2float 对全空字段的兜底值）的行被拒绝，合法行保留。"""
    ok = _bar("2024-01-02 00:00:00")
    zero = _bar("2024-01-03 00:00:00", open_price=0.0, high=0.0, low=0.0, close=0.0)

    valid, rejected, warnings = validate(pd.DataFrame([ok, zero]))

    assert rejected == 1
    assert len(valid) == 1
    assert list(valid["time_key"]) == ["2024-01-02 00:00:00"]
    assert warnings == []


def test_validate_rejects_high_lower_than_low():
    """high < low 的高低倒挂行被拒绝。"""
    bad = _bar("2024-01-02 00:00:00", open_price=9.5, high=9.0, low=10.0, close=9.5)

    valid, rejected, warnings = validate(pd.DataFrame([bad]))

    assert rejected == 1
    assert valid.empty
    assert warnings == []


def test_validate_rejects_non_monotonic_time():
    """time_key 相对已见最大值回退的行被拒绝，并给出乱序告警。"""
    df = pd.DataFrame(
        [
            _bar("2024-01-02 00:00:00"),
            _bar("2024-01-04 00:00:00"),
            # 回退到 01-04 之前 → 乱序拒绝
            _bar("2024-01-03 00:00:00"),
        ]
    )

    valid, rejected, warnings = validate(df)

    assert rejected == 1
    assert list(valid["time_key"]) == ["2024-01-02 00:00:00", "2024-01-04 00:00:00"]
    assert any("时间乱序" in w for w in warnings)


def test_klu_check_raises_on_high_not_max():
    """high 不是四个价格的最大值时，CKLine_Unit 构造抛 KL_DATA_INVALID。"""
    kl_dict = {
        DATA_FIELD.FIELD_TIME: CTime(2024, 1, 2, 0, 0),
        DATA_FIELD.FIELD_OPEN: 10.0,
        DATA_FIELD.FIELD_HIGH: 9.0,  # 不是最大：max(open, close) = 10.0
        DATA_FIELD.FIELD_LOW: 8.0,
        DATA_FIELD.FIELD_CLOSE: 9.5,
    }

    with pytest.raises(CChanException) as exc_info:
        CKLine_Unit(kl_dict)

    assert exc_info.value.errcode == ErrCode.KL_DATA_INVALID
    assert "high price" in str(exc_info.value)
