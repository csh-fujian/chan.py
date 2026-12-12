"""Phase 1 端到端对照验收：麦蕊（主源）vs BaoStock（备份源）。

默认 **跳过**：需要环境变量 ``MAIRUI_LICENCE``。运行方式：

.. code-block:: bash

    MAIRUI_LICENCE=<证书> .venv/Scripts/python.exe -m pytest tests/integration/ -v

覆盖的验收点：

1. 同一 code、同一区间，两源日线 ``time_key`` 序列完全一致；
2. 日线 QFQ 收盘价在容差内一致（麦蕊 ``fr`` 等比前复权 vs BaoStock
   ``adjustflag=2``）；停牌 bar 在比较前按同一口径剔除；
3. 库内日线为 ``autype='QFQ'``、``source='mairui'``，分钟线（若存在）必须是
   ``autype='NONE'``，且同一 (code, kl_type, time_key) 不得混写两种口径；
4. 周线 ``time_key`` 落在该周最后一个交易日，未走完的周不入库（联网 + 离线
   两段：联网校验真实返回值，离线固定日历边界与 2026-12-06 周日归一）；
5. 停牌 bar 未入库：BaoStock 有、库内没有的日期必须都是零成交（停牌）bar；
6. 额外：``source`` 100% 非 NULL、日线 ``time_key`` 100% 符合规范格式；
7. 额外：分钟线联网拉取后按 ``autype='NONE'``/``source='mairui'`` 落临时库；
8. 额外：灌数持锁的短暂窗口内读路径不抛锁异常（临时库模拟，不碰生产库）。

外部依赖不可达时不伪造结果：麦蕊不可达 → 依赖联网麦蕊的用例 ``skip``（降级为
只验库内麦蕊侧）；BaoStock 不可达 → 依赖 BaoStock 的用例 ``skip``。证书读取统一
走 :func:`tests.integration.licence_util.read_licence`（剥离 ``mairui：`` 等前缀），
值不写入任何断言或日志。
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

import pytest

from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE
from tests.integration.licence_util import LICENCE_ENV, read_licence

#: 证书只用于决定是否运行；值绝不落日志/断言。
_LICENCE_ENV = LICENCE_ENV

pytestmark = pytest.mark.skipif(
    not os.environ.get(_LICENCE_ENV, "").strip(),
    reason=f"需要 {_LICENCE_ENV} 证书（集成测试默认跳过）",
)

#: 代表性标的：沪主板 / 深主板 / 科创板 / 创业板各一只。
SAMPLE_CODES = ("sh.600000", "sz.000001", "sh.688001", "sz.300001")

#: 已知停牌样本：2025-11-14/17/18 三根 BaoStock 零成交 bar，麦蕊侧已剔除。
SUSPENSION_CODE = "sz.301027"
SUSPENSION_DAYS = (
    "2025-11-14 00:00:00",
    "2025-11-17 00:00:00",
    "2025-11-18 00:00:00",
)
ALL_CODES = (*SAMPLE_CODES, SUSPENSION_CODE)

#: 对照区间固定到库内水位（2026-12-11），避免「今天」随运行日漂移。
RANGE_BEGIN = "2023-01-01"
RANGE_END = "2026-12-11"

#: 收盘价相对误差容差。T10 实测 2023 年后最大约 0.12%；留一倍余量。
CLOSE_TOLERANCE = 0.005

#: 分钟级 kl_type 名称集合（值小于 K_DAY）。
MINUTE_KL_NAMES = frozenset(
    kt.name for kt in KL_TYPE if kt.value < KL_TYPE.K_DAY.value
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _time_key(klu) -> str:
    from ChanAnalyse.DataAPI.KLineStore import ctime_to_str

    return ctime_to_str(klu.time)


def _metric(klu, key):
    metric = getattr(getattr(klu, "trade_info", None), "metric", {}) or {}
    return metric.get(key)


def _is_suspended_like(klu) -> bool:
    """BaoStock 侧停牌 bar：日线成交量为 0 且成交额为 0（价格字段是复制的前收）。

    与 ``MairuiAPI._is_suspended_row`` 对日线及以上的「双 0」判定一致，使两源
    在比较时可以按同一口径剔除停牌日。
    """
    volume = _metric(klu, "volume")
    turnover = _metric(klu, "turnover")
    if volume is None or turnover is None:
        return False
    try:
        return float(volume) == 0.0 and float(turnover) == 0.0
    except (TypeError, ValueError):
        return False


def _fetch_mairui(code, k_type, begin, end, autype):
    """拉取麦蕊 K 线；证书无效/接口不可达时 skip（降级为只验库内麦蕊侧）。"""
    from ChanAnalyse.DataAPI.mairui_client import MairuiError
    from ChanAnalyse.DataAPI.MairuiAPI import CMairui

    licence = read_licence()
    if not licence:
        pytest.skip("未找到麦蕊证书（环境变量或 lisence.md）")
    # 生产 CMairui 从环境变量读证书；这里写回剥离前缀后的纯证书。
    os.environ[_LICENCE_ENV] = licence

    try:
        CMairui.do_init()
        api = CMairui(
            code=code,
            k_type=k_type,
            begin_date=begin,
            end_date=end,
            autype=autype,
        )
        return list(api.get_kl_data())
    except MairuiError as exc:
        pytest.skip(f"麦蕊不可达，降级为只验库内麦蕊侧：{exc}")
    except RuntimeError as exc:
        pytest.skip(f"麦蕊证书/配置不可用，降级为只验库内麦蕊侧：{exc}")
    finally:
        with contextlib.suppress(Exception):  # 清理失败不应影响验收结论
            CMairui.do_close()


def _fetch_baostock(code, k_type, begin, end, autype):
    """拉取 BaoStock K 线；不可达时 skip，不伪造对照结果。"""
    from ChanAnalyse.DataAPI.BaoStockAPI import CBaoStock

    try:
        CBaoStock.do_init()
        api = CBaoStock(
            code=code,
            k_type=k_type,
            begin_date=begin,
            end_date=end,
            autype=autype,
            repair_bad_ohlc=True,
        )
        return list(api.get_kl_data())
    except Exception as exc:  # noqa: BLE001 - baostock 的失败形态不统一
        pytest.skip(f"BaoStock 不可达，跳过对照：{type(exc).__name__}: {exc}")
    finally:
        with contextlib.suppress(Exception):
            CBaoStock.do_close()


@pytest.fixture(scope="module")
def store():
    """生产 DuckDB（只读）；库不存在时跳过。"""
    from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH, KLineStore

    path = _repo_root() / DEFAULT_DB_PATH
    if not path.exists():
        pytest.skip(f"DuckDB 不存在：{path}")
    instance = KLineStore(str(path), read_only=True)
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture(scope="module")
def pairs():
    """每个样本的 (麦蕊 bar, BaoStock 非停牌 bar)，模块内只拉一次。"""
    result = {}
    for code in SAMPLE_CODES:
        mairui = _fetch_mairui(
            code, KL_TYPE.K_DAY, RANGE_BEGIN, RANGE_END, AUTYPE.QFQ
        )
        baostock = _fetch_baostock(
            code, KL_TYPE.K_DAY, RANGE_BEGIN, RANGE_END, AUTYPE.QFQ
        )
        result[code] = (
            mairui,
            [klu for klu in baostock if not _is_suspended_like(klu)],
        )
    return result


# ---------------------------------------------------------------------------
# 1. 时间语义：time_key 序列完全一致
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("code", SAMPLE_CODES)
def test_same_code_same_range_time_semantics_match(pairs, code):
    """同一 code、同一区间，麦蕊与 BaoStock 的日线 time_key 序列逐项一致。"""
    mairui, baostock = pairs[code]
    mairui_keys = [_time_key(klu) for klu in mairui]
    baostock_keys = [_time_key(klu) for klu in baostock]

    assert mairui_keys, f"{code} 麦蕊未返回任何日线"
    assert baostock_keys, f"{code} BaoStock 未返回任何日线（剔除停牌后）"
    assert mairui_keys == sorted(mairui_keys), f"{code} 麦蕊 time_key 非升序"
    assert len(set(mairui_keys)) == len(mairui_keys), f"{code} 麦蕊 time_key 有重复"

    if mairui_keys != baostock_keys:
        mismatch = next(
            (
                (idx, left, right)
                for idx, (left, right) in enumerate(zip(mairui_keys, baostock_keys))
                if left != right
            ),
            None,
        )
        raise AssertionError(
            f"{code} time_key 序列不一致：麦蕊 {len(mairui_keys)} 根，"
            f"BaoStock {len(baostock_keys)} 根；首个差异 {mismatch}"
        )


# ---------------------------------------------------------------------------
# 2. 复权口径：日线收盘价在容差内一致
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("code", SAMPLE_CODES)
def test_daily_close_prices_match_within_tolerance(pairs, code):
    """QFQ 日线收盘价与 BaoStock（adjustflag=2）相对误差 <= 0.5%。"""
    mairui, baostock = pairs[code]
    mairui_close = {_time_key(klu): float(klu.close) for klu in mairui}
    baostock_close = {_time_key(klu): float(klu.close) for klu in baostock}

    missing_in_baostock = sorted(set(mairui_close) - set(baostock_close))
    missing_in_mairui = sorted(set(baostock_close) - set(mairui_close))
    assert not missing_in_baostock, f"{code} 麦蕊有、BaoStock 无：{missing_in_baostock[:5]}"
    assert not missing_in_mairui, f"{code} BaoStock 有、麦蕊无：{missing_in_mairui[:5]}"

    diffs = {
        key: abs(mairui_close[key] - baostock_close[key]) / baostock_close[key]
        for key in mairui_close
        if baostock_close[key] > 0
    }
    worst_key, worst = max(diffs.items(), key=lambda item: item[1])
    assert worst <= CLOSE_TOLERANCE, (
        f"{code} 最大收盘价相对误差 {worst:.4%} @ {worst_key}"
        f"（麦蕊 {mairui_close[worst_key]} vs BaoStock {baostock_close[worst_key]}，"
        f"容差 {CLOSE_TOLERANCE:.2%}）"
    )


@pytest.mark.parametrize("code", SAMPLE_CODES)
def test_stored_mairui_day_time_keys_match_baostock(store, code):
    """落库的麦蕊日线与 BaoStock 的 time_key 序列一致（麦蕊不可达时的降级验收）。"""
    stored = store.query(code, "K_DAY", "QFQ", begin=RANGE_BEGIN, end=RANGE_END)
    baostock = [
        klu
        for klu in _fetch_baostock(
            code, KL_TYPE.K_DAY, RANGE_BEGIN, RANGE_END, AUTYPE.QFQ
        )
        if not _is_suspended_like(klu)
    ]
    stored_keys = list(stored["time_key"])
    baostock_keys = [_time_key(klu) for klu in baostock]
    assert stored_keys, f"{code} 库内无麦蕊日线"
    assert stored_keys == baostock_keys, (
        f"{code} 库内 time_key 与 BaoStock 不一致：库内 {len(stored_keys)} 根，"
        f"BaoStock {len(baostock_keys)} 根"
    )


@pytest.mark.parametrize("code", SAMPLE_CODES)
def test_stored_mairui_day_closes_match_baostock(store, code):
    """落库的麦蕊日线收盘价与 BaoStock QFQ 在容差内一致（降级验收）。"""
    stored = store.query(code, "K_DAY", "QFQ", begin=RANGE_BEGIN, end=RANGE_END)
    stored_close = dict(zip(stored["time_key"], stored["close"]))
    baostock_close = {
        _time_key(klu): float(klu.close)
        for klu in _fetch_baostock(
            code, KL_TYPE.K_DAY, RANGE_BEGIN, RANGE_END, AUTYPE.QFQ
        )
        if not _is_suspended_like(klu)
    }

    assert set(stored_close) == set(baostock_close)
    diffs = {
        key: abs(float(stored_close[key]) - baostock_close[key]) / baostock_close[key]
        for key in stored_close
        if baostock_close[key] > 0
    }
    worst_key, worst = max(diffs.items(), key=lambda item: item[1])
    assert worst <= CLOSE_TOLERANCE, (
        f"{code} 库内麦蕊与 BaoStock 最大收盘价相对误差 {worst:.4%} @ {worst_key}"
        f"（容差 {CLOSE_TOLERANCE:.2%}）"
    )


# ---------------------------------------------------------------------------
# 3. 落库口径：日线 QFQ / source=mairui；分钟线 NONE；无混写
# ---------------------------------------------------------------------------
def test_day_rows_are_mairui_qfq_and_source_not_null(store):
    """日线全部 QFQ+mairui；分钟级若有数据必须 NONE；source 无 NULL。"""
    groups = store.execute(
        "SELECT kl_type, autype, source, COUNT(*) FROM kline "
        "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"
    )
    assert groups, "kline 表为空"

    for kl_type, autype, source, count in groups:
        assert source == "mairui", f"{kl_type}/{autype} 出现非麦蕊来源：{source!r}（{count} 行）"

    day_autypes = {autype for kl_type, autype, _, _ in groups if kl_type == "K_DAY"}
    assert day_autypes == {"QFQ"}, f"日线复权口径不是唯一 QFQ：{day_autypes}"

    minute_autypes = {
        autype
        for kl_type, autype, _, _ in groups
        if kl_type in MINUTE_KL_NAMES
    }
    assert minute_autypes <= {"NONE"}, f"分钟线出现非 NONE 口径：{minute_autypes}"

    source_nulls = store.execute("SELECT COUNT(*) FROM kline WHERE source IS NULL")[0][0]
    assert source_nulls == 0, f"source 为 NULL 的行数：{source_nulls}"

    codes = store.execute("SELECT COUNT(DISTINCT code) FROM kline")[0][0]
    assert codes == 200, f"股池应为 200 只，实际 {codes} 只"

    non_positive = store.execute(
        "SELECT COUNT(*) FROM kline WHERE open <= 0 OR high <= 0 OR low <= 0 OR close <= 0"
    )[0][0]
    assert non_positive == 0, f"存在非正价格行：{non_positive}"


def test_no_same_bar_mixed_autype(store):
    """同一 (code, kl_type, time_key) 不得同时存在两种 autype（换源口径混写）。"""
    rows = store.execute(
        "SELECT code, kl_type, time_key, COUNT(DISTINCT autype) AS n "
        "FROM kline GROUP BY 1, 2, 3 HAVING COUNT(DISTINCT autype) > 1 LIMIT 10"
    )
    assert rows == [], f"同一根 bar 混写多种复权口径：{rows}"


def test_minute_none_day_qfq_contract():
    """分钟级 NONE、日线及以上 QFQ 的口径契约（代码级）。"""
    from ChanAnalyse.Common.CEnum import autype_for
    from ChanAnalyse.DataAPI.MairuiAPI import _dividend_for

    for kt in (KL_TYPE.K_1M, KL_TYPE.K_5M, KL_TYPE.K_15M, KL_TYPE.K_30M, KL_TYPE.K_60M):
        assert autype_for(kt) is AUTYPE.NONE
        # 麦蕊分钟级只有不复权：无论请求 QFQ 与否都映射为 n。
        assert _dividend_for(kt, AUTYPE.QFQ) == "n"
    assert autype_for(KL_TYPE.K_DAY) is AUTYPE.QFQ
    assert autype_for(KL_TYPE.K_WEEK) is AUTYPE.QFQ
    # 日线 QFQ 必须是等比前复权 fr（不是减法前复权 f）。
    assert _dividend_for(KL_TYPE.K_DAY, AUTYPE.QFQ) == "fr"
    assert _dividend_for(KL_TYPE.K_DAY, AUTYPE.NONE) == "n"


def test_live_minute_bars_are_stored_as_none(tmp_path):
    """联网：麦蕊 5 分钟线按 ``autype='NONE'``/``source='mairui'`` 落临时库。"""
    import pandas as pd

    from ChanAnalyse.DataAPI.IngestUtil import klu_to_row
    from ChanAnalyse.DataAPI.KLineStore import KLineStore

    code = "sh.600000"
    bars = _fetch_mairui(code, KL_TYPE.K_5M, "2026-12-07", "2026-12-11", AUTYPE.NONE)
    assert bars, f"{code} 麦蕊未返回任何 5 分钟线"

    rows = [
        klu_to_row(klu, code, KL_TYPE.K_5M, AUTYPE.NONE, source="mairui")
        for klu in bars
    ]
    frame = pd.DataFrame(rows)
    assert set(frame["autype"]) == {"NONE"}
    assert set(frame["source"]) == {"mairui"}

    with KLineStore(str(tmp_path / "live_minute.duckdb")) as store:
        written = store.upsert(frame)
        stored = store.query(code, "K_5M", "NONE")

    assert written == len(frame)
    assert len(stored) == len(frame)
    assert set(stored["autype"]) == {"NONE"}
    assert set(stored["source"]) == {"mairui"}
    assert stored["time_key"].str.match(
        r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:00$"
    ).all()


# ---------------------------------------------------------------------------
# 4. time_key 规范格式
# ---------------------------------------------------------------------------
def test_day_time_key_format_is_canonical(store):
    """日线 time_key 100% 为 ``YYYY-MM-DD 00:00:00``，且不落在周末。"""
    bad = store.execute(
        r"SELECT COUNT(*) FROM kline WHERE kl_type = 'K_DAY' "
        r"AND NOT regexp_matches(time_key, '^\d{4}-\d{2}-\d{2} 00:00:00$')"
    )[0][0]
    assert bad == 0, f"日线 time_key 格式违例 {bad} 行"

    weekend = store.execute(
        "SELECT COUNT(*) FROM kline WHERE kl_type = 'K_DAY' "
        "AND dayofweek(strptime(time_key, '%Y-%m-%d %H:%M:%S')) IN (0, 6)"
    )[0][0]
    assert weekend == 0, f"日线 time_key 落在周末 {weekend} 行"


# ---------------------------------------------------------------------------
# 5. 周线时间语义
# ---------------------------------------------------------------------------
def test_week_bar_time_key_is_last_trading_day():
    """联网：周线 time_key 必须是该周最后一个交易日；未走完的周不入库。"""
    from datetime import datetime

    import exchange_calendars as xcals
    import pandas as pd

    from ChanAnalyse.DataAPI.IngestUtil import expected_latest_time_key

    code = "sh.600000"
    today = datetime.now().strftime("%Y-%m-%d")
    bars = _fetch_mairui(code, KL_TYPE.K_WEEK, "2025-01-01", today, AUTYPE.QFQ)
    assert bars, f"{code} 麦蕊未返回任何周线"

    cal = xcals.get_calendar("XSHG")
    sessions = cal.sessions
    periods = sessions.to_period("W")
    last_covered = cal.last_session.date()

    keys = []
    for klu in bars:
        day = pd.Timestamp(klu.time.year, klu.time.month, klu.time.day)
        if day.date() > last_covered:
            pytest.skip(
                f"XSHG 日历仅覆盖到 {last_covered}，无法校验 {day.date()} 的周线归属"
            )
        keys.append(_time_key(klu))
        assert cal.is_session(day), f"{code} 周线 time_key {day.date()} 不是交易日"
        period = day.to_period("W")
        same_week = sessions[periods == period]
        assert len(same_week) > 0, f"{code} 周线 {day.date()} 所在自然周无交易日"
        assert day == same_week[-1], (
            f"{code} 周线 {day.date()} 不是该周最后交易日（应为 {same_week[-1].date()}）"
        )

    expected = expected_latest_time_key(KL_TYPE.K_WEEK, cal)
    if expected is None:
        pytest.skip("XSHG 日历未覆盖当前日期，无法判定应存在的最新周线")
    assert keys == sorted(keys), f"{code} 周线 time_key 非升序"
    assert keys[-1] <= expected, (
        f"{code} 出现未走完的周 bar：最新 {keys[-1]} > 应有 {expected}"
    )
    # 原始 t=2026-12-06（周日）所在周应归一到 2026-12-04（周五），
    # 不能保留周日 key（2026-12-05 是周六，不是交易日）。
    assert "2026-12-04 00:00:00" in keys
    assert "2026-12-06 00:00:00" not in keys


def test_unfinished_week_bar_is_filtered():
    """离线：周日 key 归一到最后交易日；未走完的周被判定为应过滤。"""
    from datetime import date

    from ChanAnalyse.DataAPI.MairuiAPI import (
        _is_unfinished_period_bar,
        normalize_bar_time,
    )

    # 2026-12-13（周日）→ 该周最后交易日 2026-12-11（周五）。
    ct = normalize_bar_time("2026-12-13", KL_TYPE.K_WEEK)
    assert (ct.year, ct.month, ct.day) == (2026, 12, 11)
    # 国庆长假周：2026-10-04（周日）→ 2026-09-30（周三，节前最后交易日）。
    ct = normalize_bar_time("2026-10-04", KL_TYPE.K_WEEK)
    assert (ct.year, ct.month, ct.day) == (2026, 9, 30)

    # 周期未走完（as_of 在周内）→ True；走完 → False。
    assert (
        _is_unfinished_period_bar("2026-12-13", KL_TYPE.K_WEEK, date(2026, 12, 9))
        is True
    )
    assert (
        _is_unfinished_period_bar("2026-12-13", KL_TYPE.K_WEEK, date(2026, 12, 11))
        is False
    )
    assert (
        _is_unfinished_period_bar("2026-10-04", KL_TYPE.K_WEEK, date(2026, 9, 29))
        is True
    )
    assert (
        _is_unfinished_period_bar("2026-10-04", KL_TYPE.K_WEEK, date(2026, 9, 30))
        is False
    )


def test_week_sunday_2026_12_06_maps_to_friday():
    """麦蕊周线 t=2026-12-06（周日）→ 2026-12-04（周五）。

    注意 2026-12-05 是周六，不是交易日；该周周五为 12-04。
    """
    from datetime import date

    from ChanAnalyse.DataAPI.MairuiAPI import normalize_bar_time

    assert date(2026, 12, 5).weekday() == 5  # Saturday
    ct = normalize_bar_time("2026-12-06", KL_TYPE.K_WEEK)
    assert (ct.year, ct.month, ct.day) == (2026, 12, 4)
    assert date(ct.year, ct.month, ct.day).weekday() == 4  # Friday


# ---------------------------------------------------------------------------
# 6. 停牌 bar 未入库
# ---------------------------------------------------------------------------
def test_suspended_bars_not_stored(store):
    """库内日期必须是 BaoStock 日期的子集；缺失日期必须都是停牌（零成交）bar。"""
    missing_by_code = {}
    for code in ALL_CODES:
        db_keys = {
            row[0]
            for row in store.execute(
                "SELECT time_key FROM kline WHERE code = ? AND kl_type = 'K_DAY' "
                "AND autype = 'QFQ' AND time_key >= ? AND time_key <= ?",
                [code, f"{RANGE_BEGIN} 00:00:00", f"{RANGE_END} 23:59:59"],
            )
        }
        baostock_bars = {
            _time_key(klu): klu
            for klu in _fetch_baostock(
                code, KL_TYPE.K_DAY, RANGE_BEGIN, RANGE_END, AUTYPE.QFQ
            )
        }

        invented = sorted(db_keys - set(baostock_bars))
        assert not invented, f"{code} 库内存在 BaoStock 没有的日期：{invented[:5]}"

        missing = sorted(set(baostock_bars) - db_keys)
        missing_by_code[code] = missing
        non_suspended = [
            key for key in missing if not _is_suspended_like(baostock_bars[key])
        ]
        assert not non_suspended, (
            f"{code} 缺失日期不是停牌 bar（不应被剔除）：{non_suspended[:5]}"
        )

    expected_missing = set(SUSPENSION_DAYS)
    actual_missing = set(missing_by_code[SUSPENSION_CODE])
    assert expected_missing <= actual_missing, (
        f"{SUSPENSION_CODE} 已知停牌日未全部表现为缺口："
        f"期望包含 {sorted(expected_missing)}，实际缺口 {sorted(actual_missing)[:10]}"
    )


# ---------------------------------------------------------------------------
# 7. 额外：读路径在灌数持锁窗口内不抛锁异常
# ---------------------------------------------------------------------------
def test_reader_waits_out_short_writer_lock(tmp_path):
    """另一进程短暂持锁时，KLineStore 读路径应自旋等待并成功，而非抛锁异常。

    必须在**子进程**里持锁：同进程内同时开 read_only 与读写连接会命中 DuckDB
    的「configuration 不一致」错误，那不是生产形态（灌数与 WebAPI 是不同进程）。
    """
    import subprocess
    import sys
    import time

    import pandas as pd

    from ChanAnalyse.DataAPI.KLineStore import KLineStore

    db_path = tmp_path / "lock.duckdb"
    seed = KLineStore(str(db_path))
    seed.upsert(
        pd.DataFrame(
            [
                {
                    "code": "sh.600000",
                    "kl_type": "K_DAY",
                    "autype": "QFQ",
                    "time_key": "2026-12-11 00:00:00",
                    "open": 1.0,
                    "high": 1.0,
                    "low": 1.0,
                    "close": 1.0,
                    "volume": 1.0,
                    "turnover": 1.0,
                    "turnover_rate": None,
                    "source": "mairui",
                }
            ]
        )
    )
    seed.close()

    reader = KLineStore(str(db_path), read_only=True)
    writer_code = (
        "import sys, time, duckdb\n"
        "conn = duckdb.connect(sys.argv[1])\n"
        "print('ready', flush=True)\n"
        "time.sleep(float(sys.argv[2]))\n"
        "conn.close()\n"
    )
    writer = subprocess.Popen(
        [sys.executable, "-c", writer_code, str(db_path), "1.2"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = writer.stdout.readline().strip()
        assert ready == "ready", f"持锁子进程未就绪：{ready!r}"
        started = time.time()
        frame = reader.query("sh.600000", "K_DAY", "QFQ")
        elapsed = time.time() - started
    finally:
        try:
            writer.communicate(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - 兜底清理
            writer.kill()
            writer.communicate()
        reader.close()

    assert len(frame) == 1
    assert frame.iloc[0]["close"] == pytest.approx(1.0)
    # 读方应等待写锁释放（约 1.2s），但不得超过 30 × 0.2s 的重试上限。
    assert 0.2 <= elapsed < 6.0, f"读方等待 {elapsed:.2f}s 不符合自旋重试预期"
