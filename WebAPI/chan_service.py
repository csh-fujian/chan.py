# -*- coding: utf-8 -*-
"""
缠论计算服务 — /api/klines 与 QA 结构注入共用的计算链路。

从 main.py 最小化抽出（PERIOD_MAP / _resolve_kl_type / _resolve_data_src / _compute_chan），
main.py 的 /api/klines 行为保持不变；QA 结构注入（kline-page-change design D8.4）经
get_serialized_chan() 复用同一链路（_compute_chan + serialize_chan + chan_stable_prefix 缓存）。
"""

import os
from typing import Optional

from fastapi import HTTPException

from ChanAnalyse.Chan import CChan
from ChanAnalyse.ChanConfig import CChanConfig
from ChanAnalyse.Common.CEnum import DATA_SRC, KL_TYPE, autype_for

from .cache import get_chan_cache
from .config_fingerprint import config_fingerprint
from .serializer import serialize_chan

# ---- 周期字符串 -> KL_TYPE 映射 ----
# 与 DuckDB kl_store 实际保存的 kl_type 对齐：K_5M/K_15M/K_30M/K_60M/K_DAY/K_WEEK/K_MON
# （"1m"/"1h" 为旧值别名，保留以兼容历史请求）
# bsp-page-change D1：bsp 模块词表 "D"/"W"/"M" 映射到 K_DAY/K_WEEK/K_MON（保留 "1d"/"1w"/"1M"
# 旧键，K 线页既有请求不受影响）
PERIOD_MAP: dict[str, KL_TYPE] = {
    "1m": KL_TYPE.K_1M,
    "5m": KL_TYPE.K_5M,
    "15m": KL_TYPE.K_15M,
    "30m": KL_TYPE.K_30M,
    "60m": KL_TYPE.K_60M,
    "1h": KL_TYPE.K_60M,
    "1d": KL_TYPE.K_DAY,
    "1w": KL_TYPE.K_WEEK,
    "1M": KL_TYPE.K_MON,
    "D": KL_TYPE.K_DAY,
    "W": KL_TYPE.K_WEEK,
    "M": KL_TYPE.K_MON,
}

# ---- 词表桥接（bsp-page-change design D1，引擎与 router 共用）----
# bsp 词表规范值（canonical）：30m/60m/D/W/M；旧别名（1d/1h/1M…）归一到规范值。
# 三套词表：页面/bsp_index 用 canonical（D…）、K 线页请求用 1d…（PERIOD_MAP 同收）、
# DuckDB/RecomputeCursor 用枚举名（K_DAY…）。枚举名只在 RecomputeCursor 边界出现。
PERIOD_CANONICAL: dict[KL_TYPE, str] = {
    KL_TYPE.K_1M: "1m",
    KL_TYPE.K_5M: "5m",
    KL_TYPE.K_15M: "15m",
    KL_TYPE.K_30M: "30m",
    KL_TYPE.K_60M: "60m",
    KL_TYPE.K_DAY: "D",
    KL_TYPE.K_WEEK: "W",
    KL_TYPE.K_MON: "M",
}


def resolve_period(period: str) -> tuple[str, KL_TYPE, str]:
    """周期词表桥接：任意 PERIOD_MAP 键 → (canonical 词表值, KL_TYPE, DuckDB 枚举名)。

    非法值沿用 _resolve_kl_type 的 400 行为。canonical 用于 bsp_index/chan_structure/
    chan_snapshot 的 kl_type 列；枚举名只用于 RecomputeCursor 与 DuckDB 边界。
    """
    kl_type = _resolve_kl_type(period)
    return PERIOD_CANONICAL[kl_type], kl_type, kl_type.name


def period_of_db_name(db_name: str) -> str | None:
    """DuckDB 枚举名（如 "K_DAY"）→ bsp canonical 词表（如 "D"）；未知返回 None。"""
    try:
        return PERIOD_CANONICAL[KL_TYPE[db_name]]
    except KeyError:
        return None


def _resolve_kl_type(period: str) -> KL_TYPE:
    """将前端周期字符串转换为 KL_TYPE 枚举，非法值抛出 400。"""
    kl_type = PERIOD_MAP.get(period)
    if kl_type is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported period: {period!r}. "
                f"Valid values: {list(PERIOD_MAP.keys())}"
            ),
        )
    return kl_type


def _resolve_data_src(period: str) -> str:
    """
    确定数据源。

    优先使用 DuckDB 离线源；如果 DuckDB 文件不存在，对日线使用 BaoStock 兜底。
    其他周期在 DuckDB 缺失时报错。
    """
    from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH, path_available

    if path_available(DEFAULT_DB_PATH):
        return "custom:DuckDBAPI.CDuckDB"

    if period == "1d":
        return DATA_SRC.BAO_STOCK

    raise HTTPException(
        status_code=404,
        detail=(
            f"DuckDB file {DEFAULT_DB_PATH!r} not found, "
            f"and BaoStock fallback only supports daily ('1d') period."
        ),
    )


# ---- 阶梯佐证轴的子级别映射（chan-bsp-ladder-change design D3）----
# 本级别 → 共振判定的直接子级别（单级直连，无跨级传递）：
# 5m→(30m 的子级)、30m→5m、D→30m、W→D、M→W。
# 语义约束：每个级别只看**直接一级**子级别的买卖点做共振判定，不递归——
# 5m 信号只佐证 30m 的 L1，不会经 30m 传递影响 D/W/M 的判定。
# 5m 自身无子级（最低级别）；60m 不在用户指定链（5m→30m→D→W→M）中，
# 按 30m 同档处理配 5m。
SUB_LEVEL_MAP: dict[KL_TYPE, KL_TYPE] = {
    KL_TYPE.K_30M: KL_TYPE.K_5M,
    KL_TYPE.K_60M: KL_TYPE.K_5M,
    KL_TYPE.K_DAY: KL_TYPE.K_30M,
    KL_TYPE.K_WEEK: KL_TYPE.K_DAY,
    KL_TYPE.K_MON: KL_TYPE.K_WEEK,
}


def resolve_sub_level(kl_type: KL_TYPE) -> Optional[KL_TYPE]:
    """阶梯佐证轴的子级别解析（单级直连）：30m/60m→5m、D→30m、W→D、M→W；
    5m 及以下无子级返回 None。不做跨级传递（D 的佐证轴只看 30m，不看 5m）。
    """
    return SUB_LEVEL_MAP.get(kl_type)


def _make_chan_config() -> CChanConfig:
    """构造 /api/klines 链路使用的 CChanConfig。

    单独抽出以便上层计算买卖点配置指纹——指纹必须来自**同一个**配置对象，
    否则缓存校验与实际计算可能用到不同口径。

    口径来源（design D1 三层优先级，由 `chan_config_store.build_conf()` 统一落地）：
        内核默认  →  `bsp_preset` 档位展开  →  用户 overrides（配置抽屉保存）

    本入口只负责叠加自己的运行模式键（`trigger_step=False` 批量、
    `kl_data_check=False` 关闭数据校验）；买卖点参数一律来自用户配置，
    不在此处硬编码，否则会绕过配置抽屉、使本入口与落库链路口径不一致。
    """
    from .chan_config_store import build_conf

    return CChanConfig(build_conf({"trigger_step": False, "kl_data_check": False}))


def _compute_chan(symbol: str, kl_type: KL_TYPE, data_src: str) -> CChan:
    """创建 CChan 实例并执行完整计算。"""
    chan = CChan(
        code=symbol,
        data_src=data_src,
        lv_list=[kl_type],
        config=_make_chan_config(),
        autype=autype_for(kl_type),
    )
    return chan


def _duckdb_path() -> str:
    """DuckDB 单文件路径（Data/kl_store.duckdb）。"""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "Data", "kl_store.duckdb")


def _query_kline_meta(symbol: str, kl_type: KL_TYPE) -> tuple[int, Optional[str]]:
    """DuckDB 该 (code, kl_type) 的 (行数, 最新 time_key)。单次连接查两值。

    DuckDB 文件不存在时返回 (0, None)。只读查询，复用 ``KLineStore`` 的
    只读短连接 + 锁冲突自旋：灌数持锁窗口内裸连接会直接抛错，而这个结果
    是 /api/klines 的缓存失效键，读失败会让接口返回旧数据。
    """
    db = _duckdb_path()
    from ChanAnalyse.DataAPI.KLineStore import KLineStore, path_available

    if not path_available(db):
        return 0, None

    with KLineStore(db, read_only=True) as store:
        rows = store.execute(
            "SELECT count(*), max(time_key) FROM kline "
            "WHERE code=? AND kl_type=? AND autype=?",
            [symbol, kl_type.name, autype_for(kl_type).name],
        )
    row = rows[0] if rows else None
    if not row:
        return 0, None
    return int(row[0] or 0), (str(row[1]) if row[1] else None)


def kline_available(symbol: str, kl_type: KL_TYPE,
                    min_bars: int = 3) -> tuple[bool, int]:
    """该 (code, kl_type) 是否有可用于缠论计算的 K 线数据。

    返回 (是否可用, 实际行数)。min_bars 默认 3 —— 少于 3 根连一笔都构不成，
    `CChan` 内部 `KLine_List.cal_seg_and_zs` 会对空/极短列表做 `self.lst[-1]`
    而 IndexError。提前拦截能把「数据没灌」与「计算真异常」分开，避免
    用户看到误导性的 "data source may be unavailable"。

    DuckDB 不可读（文件缺失 / 锁冲突）时**失败开放**返回 (True, 0)：宁可让
    计算链路自己报错，也不要在数据层故障时谎称「没有数据」。
    """
    try:
        n, _ = _query_kline_meta(symbol, kl_type)
    except Exception:
        return True, 0
    # DuckDB 文件不存在时 _query_kline_meta 返回 (0, None)，此时也应失败开放
    # （可能是配置了别的数据源），只有「文件在、表在、但该股该周期确实没行」才判无数据。
    from ChanAnalyse.DataAPI.KLineStore import path_available

    if not path_available(_duckdb_path()):
        return True, 0
    return n >= min_bars, n


def kline_last_timestamp(symbol: str, kl_type: KL_TYPE) -> Optional[int]:
    """DuckDB 该 (code, kl_type) 最新 K 线时间戳（毫秒）——缓存失效键。

    只读单行查询（DuckDB 并发读安全）。无数据返回 None（调用方跳过校验，
    走全量计算路径）。供 /api/klines 的缓存命中判定：新 K 线落库后水位
    变化，缓存自动失效。
    """
    try:
        _, latest = _query_kline_meta(symbol, kl_type)
    except Exception:
        return None
    if not latest:
        return None
    # time_key 存 "YYYY-MM-DD HH:MM:SS"（无时区北京时间）。与 serializer 的
    # klines.timestamp 同口径（int(klu.time.ts * 1000)，CTime 的 auto 规则
    # 对 00:00:00 会落到 23:59）—— 直接复用 CTime 保证两侧一致。
    from ChanAnalyse.Common.CTime import CTime

    y, mo, d = latest[:4], latest[5:7], latest[8:10]
    rest = latest[11:19].split(":")
    ct = CTime(int(y), int(mo), int(d),
               int(rest[0]), int(rest[1]), int(rest[2] or 0))
    return int(ct.ts * 1000)


def compute_sub_chan(symbol: str, kl_type: KL_TYPE) -> Optional[CChan]:
    """阶梯佐证轴的子级别计算（chan-bsp-ladder-change D3）。

    对日线及以上级别额外计算子级别（D→30m / W→D / M→W）CChan，供
    serializer 的佐证轴判定（L2-3 / L2-2 / L2-1）。子级别失败（数据缺失/
    计算异常）返回 None，调用方降级为不评估佐证轴（该轴不携带标签），
    不阻断主级别响应。

    计算复用 chan_stable_prefix 缓存（get_serialized_chan 同款链路），
    同一 (symbol, sub_kl_type) 重复请求不重算序列化（缓存命中返回缓存）。
    """
    sub_kl_type = resolve_sub_level(kl_type)
    if sub_kl_type is None:
        return None
    try:
        period = PERIOD_CANONICAL[sub_kl_type]
        data_src = _resolve_data_src(period)
        return _compute_chan(symbol, sub_kl_type, data_src)
    except Exception:
        return None


def get_serialized_chan(symbol: str, period: str, with_trade_metrics: bool = False) -> dict:
    """
    复用 /api/klines 计算链路取序列化缠论结构（QA 结构注入用，design D8.4）。

    _resolve_kl_type 同款周期解析 → _compute_chan + serialize_chan（含 chan_stable_prefix
    缓存写入）。调用方需自行容错（结构注入失败静默跳过）。

    with_trade_metrics=True 时 K 线附带成交额/换手率（agent 上下文需要）；写入
    缓存前会剥离这两个键，保证 /api/klines 的缓存口径始终是默认（瘦）结构。
    """
    kl_type = _resolve_kl_type(period)
    data_src = _resolve_data_src(period)
    chan = _compute_chan(symbol, kl_type, data_src)
    result = serialize_chan(chan, kl_type, with_trade_metrics=with_trade_metrics)
    get_chan_cache().set(
        symbol, kl_type,
        _without_trade_metrics(result) if with_trade_metrics else result,
        fingerprint=config_fingerprint(_make_chan_config()),
    )
    return result


_KLINE_TRADE_KEYS = ("turnover", "turnover_rate")


def _without_trade_metrics(result: dict) -> dict:
    """浅拷贝结果并剥离 K 线的成交额/换手率键（缓存只存 /api/klines 口径）。"""
    klines = result.get("klines")
    if not klines:
        return result
    return {
        **result,
        "klines": [
            {key: value for key, value in bar.items() if key not in _KLINE_TRADE_KEYS}
            for bar in klines
        ],
    }
