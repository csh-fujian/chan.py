# -*- coding: utf-8 -*-
"""
买卖点补算引擎 — 方案 C：水位驱动的幂等补算（bsp-page-change design D2/D3/D4）。

职责：
- 首次接入（D3）：DuckDB 全量 K 线 → CChan(trigger_step=True) 全量计算 →
  已确认结构落 chan_structure、买卖点落 bsp_index、pickle 快照落 chan_snapshot。
- 增量续算（D3）：读 chan_snapshot → chan_load_pickle → trigger_load(新 K 线) →
  只算未确认尾部 → 落库并更新快照；快照缺失/损坏/续算异常时回退该股票全量重算。
- 水位补算（D2）：DuckDB max(time_key)（源水位）vs recompute_cursor（处理水位），
  src > cur 才补算，否则跳过——电平触发，任意入口漏发下一次触发自动补上。
- 整套替换写入（D4）：每 (code,kl_type,autype) 事务内 DELETE→INSERT 当前买卖点全集
  → upsert 结构/快照 → 同事务推进 recompute_cursor（游标与数据同生共死）。

入口（均可重入、幂等）：
  - 服务启动 / 定时 tick / 日终调度：见 WebAPI/app.py 的 _bsp_scheduler
  - 手动 API：POST /api/bsp/catch-up（WebAPI/routers/bsp.py）
  - CLI（cron/首次全市场接入/日终兜底）：
        PYTHONPATH=. python -m WebAPI.incremental_engine --catch-up [--codes sz.000001,...]
                                                      [--periods D,60m] [--day 2026-10-01]
                                                      [--limit N] [--force]
        PYTHONPATH=. python -m WebAPI.incremental_engine --eod [--day 2026-10-01]

绝不做的事：不在灌数进程内计算（灌数持 DuckDB 单写锁）；计算侧只读 DuckDB、只写 PG。
周期词表（D1）：bsp_index/chan_structure/chan_snapshot 的 kl_type 存 bsp 词表（D/W/M/60m/30m），
DuckDB 枚举名（K_DAY…）只在 recompute_cursor 与 DuckDB 边界出现，桥接统一走 chan_service。
"""

import argparse
import logging
import os
import sys
import tempfile
import time
import zlib
from datetime import date, datetime, timedelta
from typing import Any, Optional

import psycopg2

from ChanAnalyse.Chan import CChan
from ChanAnalyse.ChanConfig import CChanConfig
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE, autype_for
from ChanAnalyse.DataAPI.DuckDBAPI import CDuckDB
from ChanAnalyse.DataAPI import sector_code
from ChanAnalyse.DataAPI.KLineStore import KLineStore, ctime_to_str
from ChanAnalyse.DataAPI.RecomputeCursor import RecomputeCursor

from .bsp_store import (
    bsp_retention_cutoff,
    get_snapshot,
    get_snapshot_fingerprint,
    persist_full_set,
    prune_expired_bsp_index,
)
from .bsp_context import compute_context_score
from .bsp_grade import apply_limit_veto, build_prev_close_map, grade_from_feature, is_bsp_at_limit
from .bsp_ladder import cal_ladder
from .bsp_sure import bsp_is_sure
from .chan_service import PERIOD_MAP, period_of_db_name, resolve_period, resolve_sub_level
from .config import DUCKDB_PATH, PG_DSN
from .config_fingerprint import config_fingerprint
from .serializer import _serialize_bi, _serialize_seg, _serialize_zs

log = logging.getLogger("incremental_engine")

# ---- 日终完成时刻（进程内存态）----
# 企微收盘推送的「等日终」用它判断当日 EOD 流水线是否已成功；由
# app.py::_bsp_eod_loop 在 run_eod_pipeline 成功后 mark_eod_ok() 写入。
# 仅内存态、不落库：重启后为 None，收盘推送会按水位/截止时间自行兜底。
_last_eod_ok_at: Optional[datetime] = None


def get_last_eod_ok_at() -> Optional[datetime]:
    """最近一次日终流水线成功完成时间（本地 naive datetime）；未跑过为 None。"""
    return _last_eod_ok_at


def mark_eod_ok(dt: Optional[datetime] = None) -> None:
    """记录日终流水线成功完成；测试可注入 dt。"""
    global _last_eod_ok_at
    _last_eod_ok_at = dt or datetime.now()


# 复权口径不再写死：分钟级只有不复权数据，日线及以上前复权——
# 统一由 `CEnum.autype_for(kl_type)` 决定（见 `_default_autype`）。
# 调用方可以显式传 autype（如重算存量 QFQ 键），缺省时按级别解析。


def _default_autype(kl_type) -> str:
    """该级别缺省复权口径（枚举名，如 "NONE"/"QFQ"）。"""
    return autype_for(kl_type).name


# ---- L1 落库开关（bsp-ladder-change design D3 修订）----
# 落库链路是否计算子级别共振（L1）。默认开启——买卖点页读 PG 落库值，
# L1 必须随整套替换写入，与 /api/klines 实时链路同口径。
# 全市场批量场景性能吃紧时可置 0（未确认行统一落 L2，与旧 D3 行为一致）。
BSP_L1_PERSIST = os.environ.get("BSP_L1_PERSIST", "1") not in ("0", "false", "False")


# ----------------------------------------------------------------------
# 词表桥接（D1）
# ----------------------------------------------------------------------

def _period_vocab(period: str) -> tuple[str, Any, str]:
    """任意周期词表 → (canonical, KL_TYPE, kl_type_db)。

    canonical 进 bsp_index/chan_structure/chan_snapshot；kl_type_db（K_DAY…）
    只进 recompute_cursor / DuckDB。
    """
    return resolve_period(period)


# ----------------------------------------------------------------------
# DuckDB 读取（只读，短连接 + 锁重试，见 KLineStore）
# ----------------------------------------------------------------------

def _duckdb_path() -> str:
    from ChanAnalyse.DataAPI.KLineStore import path_available

    return DUCKDB_PATH if path_available(DUCKDB_PATH) else "Data/kl_store.duckdb"


def _load_klus(code: str, kl_type, autype: str, begin: str | None = None):
    """从 DuckDB 读取 CKLine_Unit 列表（升序）。begin 为 time_key 字符串（含）。"""
    api = CDuckDB(code, k_type=kl_type, begin_date=begin, autype=AUTYPE[autype])
    api.db_path = _duckdb_path()
    return list(api.get_kl_data())


def source_watermark(code: str, kl_type_db: str, autype: str | None = None) -> str | None:
    """源水位 = DuckDB max(time_key)。无数据返回 None。

    autype 缺省时按 kl_type_db 解析（分钟级 NONE、日线及以上 QFQ）。
    """
    if autype is None:
        autype = _default_autype(KL_TYPE[kl_type_db])
    with KLineStore(_duckdb_path(), read_only=True) as store:
        return store.max_time_key(code, kl_type_db, autype)


# ----------------------------------------------------------------------
# pickle 快照 <-> BYTEA（复用 CChan.chan_dump_pickle/chan_load_pickle，经临时文件）
# ----------------------------------------------------------------------
SNAPSHOT_MAGIC = b"CHANZ1\x00"


def _encode_snapshot(raw: bytes) -> bytes:
    """压缩快照。全市场 5m 单键 pickle 约 40MB，不压缩会让 PG 增长到数百 GB。"""
    return SNAPSHOT_MAGIC + zlib.compress(raw, 1)


def _decode_snapshot(data: bytes) -> bytes:
    """兼容旧库未压缩 pickle；新写入的快照带 magic 前缀。"""
    if data.startswith(SNAPSHOT_MAGIC):
        return zlib.decompress(data[len(SNAPSHOT_MAGIC):])
    return data


def _dump_pickle_bytes(chan: CChan) -> bytes:
    fd, path = tempfile.mkstemp(suffix=".chanpkl")
    os.close(fd)
    try:
        chan.chan_dump_pickle(path)
        with open(path, "rb") as f:
            return _encode_snapshot(f.read())
    finally:
        os.remove(path)


def _load_pickle_chan(data: bytes) -> CChan:
    data = _decode_snapshot(data)
    fd, path = tempfile.mkstemp(suffix=".chanpkl")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return CChan.chan_load_pickle(path)
    finally:
        os.remove(path)


# ----------------------------------------------------------------------
# 计算（D3：trigger_step=True，全量与续算同一机制）
# ----------------------------------------------------------------------

def _make_chan_config() -> CChanConfig:
    """构造落库链路使用的 CChanConfig。

    单独抽出以便上层计算买卖点配置指纹——指纹必须来自**同一个**配置对象，
    否则指纹校验与实际计算可能用到不同口径。

    口径来源（design D1 三层优先级，由 `chan_config_store.build_conf()` 统一落地）：
        内核默认  →  `bsp_preset` 档位展开  →  用户 overrides（配置抽屉保存）

    本入口只负责叠加自己的运行模式键（`trigger_step=True` 步进模式，
    全量与增量续算同一机制、`kl_data_check=False`）；买卖点与结构参数一律
    来自用户配置。配置变更会导致指纹变化 → `recompute_stock` 自动转全量重算。
    """
    from .chan_config_store import build_conf

    return CChanConfig(build_conf({"trigger_step": True, "kl_data_check": False}))


def _make_chan(code: str, kl_type, autype: str) -> CChan:
    """trigger_step=True 的空 CChan（外部推送模式；构造时不做全量 load）。"""
    return CChan(
        code=code,
        data_src="custom:DuckDBAPI.CDuckDB",
        lv_list=[kl_type],
        config=_make_chan_config(),
        autype=AUTYPE[autype],
    )


def _compute_full(code: str, kl_type, autype: str) -> CChan | None:
    """首次接入/回退路径：全量 K 线一次性 trigger_load 全量计算。"""
    klus = _load_klus(code, kl_type, autype)
    if not klus:
        return None
    chan = _make_chan(code, kl_type, autype)
    chan.trigger_load({kl_type: klus})
    return chan


def _snapshot_last_time(chan: CChan, kl_type) -> str | None:
    """快照内该级别最后一根 K 线的时间（规范字符串）；快照为空返回 None。"""
    try:
        kl_list = chan[kl_type]
    except (KeyError, IndexError):
        return None
    try:
        last_klc = kl_list[-1]
        last_klu = last_klc[-1]
    except (IndexError, KeyError, TypeError):
        return None
    return ctime_to_str(last_klu.time)


def _compute_incremental(
    code: str, kl_type, autype: str, cursor: str, snapshot_bytes: bytes
) -> CChan:
    """续算路径：pickle 恢复 → trigger_load(严格晚于游标的新 K 线) → 只算未确认尾部。

    **游标与快照一致性校验**：游标落后于快照最后一根 K 线时（快照已含该 K 线），
    续算起点抬到快照最后时间之后——否则已有 K 线会被再次喂给 CChan，触发
    `kline time err, cur=..., last=...` 的时间单调性异常。游标超前于快照
    （快照比游标旧，会漏算中间 K 线）则抛错，由调用方回退全量重算。

    快照损坏/续算异常由调用方捕获并回退全量（D3）。
    """
    chan = _load_pickle_chan(snapshot_bytes)
    snap_last = _snapshot_last_time(chan, kl_type)
    if snap_last is None:
        raise RuntimeError("快照内该级别无 K 线，无法续算")
    if snap_last < cursor:
        raise RuntimeError(
            f"快照落后于游标（snapshot_last={snap_last} < cursor={cursor}），回退全量重算"
        )
    effective_cursor = max(cursor, snap_last)
    new_klus = [
        k for k in _load_klus(code, kl_type, autype, begin=effective_cursor)
        if ctime_to_str(k.time) > effective_cursor
    ]
    if new_klus:
        chan.trigger_load({kl_type: new_klus})
    return chan


# ----------------------------------------------------------------------
# 结果抽取
# ----------------------------------------------------------------------

def _ctx_num(value):
    """上下文取数的数值归一：非法/NaN/Inf → None（缺失不写 0）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _ctx_int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ctx_day(value) -> str:
    return str(value or "")[:10]


#: 市场级上下文窗口（自然日）：板块/情绪/主线只加载最近一段，避免每只股票
#: 都扫全历史。``sector_daily`` 无历史可回补，窗口外本来就没有数据。
_MARKET_WINDOW_DAYS = int(os.environ.get("BSP_CONTEXT_WINDOW_DAYS", "400"))
#: 市场级快照缓存 TTL（秒）：全市场重算时跨 code 复用，避免每只股票重复读。
_MARKET_CACHE_TTL = float(os.environ.get("BSP_CONTEXT_CACHE_TTL", "600"))

_market_snapshot: "_MarketSnapshot | None" = None
_market_snapshot_at = 0.0

#: ``sector_map.sector_type`` → ``sector_daily.sector_type``（两套编码互不相通，
#: 只能按板块名对齐；与 Phase 3.4/4.1 同一口径）。
_MEMBERSHIP_TO_DAILY = {"gn": "concept", "csrc": "csrc_industry"}


def _leaf_name(value) -> str:
    """板块名归一：mairui 的 ``industry_name`` 是完整路径，取最后一个 ``-`` 后。"""
    return str(value or "").replace("\u3000", " ").strip().split("-")[-1].strip()


def _series_row(series: dict[str, dict], day: str, stale_days: int = 10):
    """从 ``{day: row}`` 取 ``<= day`` 的最近一行；超过 stale_days 视为缺失。"""
    eligible = [value for value in series if value <= day]
    if not eligible:
        return None, None
    row_day = max(eligible)
    try:
        age = (date.fromisoformat(day) - date.fromisoformat(row_day)).days
    except (TypeError, ValueError):
        return None, None
    if age > stale_days:
        return None, None
    return series[row_day], row_day


def _rank_rows(rows: list[dict]) -> dict[str, float]:
    """当日板块强度分位（0=最强）；净流入与涨幅都缺失的板块不参与排名。"""
    scored: list[tuple[str, float]] = []
    for row in rows or []:
        code = str(row.get("sector_code") or "")
        if not code:
            continue
        value = _ctx_num(row.get("net_inflow"))
        if value is None:
            value = _ctx_num(row.get("change_pct"))
        if value is None:
            continue
        scored.append((code, value))
    scored.sort(key=lambda item: item[1], reverse=True)
    denominator = len(scored) - 1
    return {
        code: ((index / denominator) if denominator > 0 else 0.0)
        for index, (code, _value) in enumerate(scored)
    }


def _market_events(kind: str, start: str, end: str) -> list[dict]:
    """分页读区间内的预测台账（单类）；失败返回 ``[]``（调用方记缺失）。"""
    from .predictions import prediction_store

    items: list[dict] = []
    page = 1
    while page <= 20:
        result = prediction_store.list_events(
            kind=kind,
            date_from=start,
            date_to=end,
            page=page,
            page_size=500,
        ) or {}
        batch = result.get("items") or []
        items.extend(batch)
        total = result.get("total") or 0
        if not batch or len(batch) < 500 or len(items) >= total:
            break
        page += 1
    return items


class _MarketSnapshot:
    """市场级上下文（板块/主线/情绪/结构）的共享快照。

    一次全市场重算会处理上千只股票；若每个 code 都读一遍全市场
    ``sector_daily`` 与 ``prediction_event``，查询数会爆炸。本类把与个股无关
    的市场级数据只取一次，并按 ``(sector_type, 叶子名)`` / 日期建索引；个股
    层只保留 ``money_flow_range`` 与板块归属。缓存有 TTL，过期自动重载。
    """

    def __init__(self, window_days: int = _MARKET_WINDOW_DAYS):
        from .signals import kl_reader

        self.end = date.today().isoformat()
        self.start = (
            date.today() - timedelta(days=max(1, int(window_days)))
        ).isoformat()

        try:
            rows = kl_reader.sector_daily_range(self.start, self.end) or []
        except Exception:
            log.warning("上下文板块序列读取失败（板块轴缺失）")
            rows = []
        self.sector_by_key: dict[tuple[str, str], dict[str, dict]] = {}
        by_date: dict[str, list[dict]] = {}
        for row in rows:
            day = _ctx_day(row.get("trade_date"))
            sector_type = str(row.get("sector_type") or "")
            name = _leaf_name(row.get("sector_name"))
            if not day:
                continue
            if sector_type and name:
                self.sector_by_key.setdefault((sector_type, name), {})[
                    day
                ] = row
            by_date.setdefault(day, []).append(row)
        self.sector_rank = {
            day: _rank_rows(day_rows) for day, day_rows in by_date.items()
        }

        self.mainline: dict[str, dict[str, str]] = {}
        try:
            for event in _market_events("sector_mainline", self.start, self.end):
                day = _ctx_day(event.get("trade_date"))
                key = str(event.get("target_key") or "")
                if day and key:
                    self.mainline.setdefault(day, {})[key] = str(
                        event.get("verdict") or ""
                    )
        except Exception:
            log.warning("上下文主线台账读取失败（主线缺失）")

        self.sentiment: dict[str, dict] = {}
        try:
            for event in _market_events("market_sentiment", self.start, self.end):
                day = _ctx_day(event.get("trade_date"))
                if day:
                    self.sentiment[day] = event
        except Exception:
            log.warning("上下文情绪台账读取失败（情绪缺失）")

        self.structures: dict[tuple[str, str], dict] = {}
        sector_codes = sorted(
            {
                str(row.get("sector_code"))
                for day_rows in by_date.values()
                for row in day_rows
                if row.get("sector_code")
            }
        )
        if sector_codes:
            try:
                from .sector_structure_store import list_structures

                for row in list_structures(
                    sector_codes, self.start, self.end
                ) or []:
                    day = _ctx_day(row.get("trade_date"))
                    code = str(row.get("sector_code") or "")
                    if not day or not code:
                        continue
                    key = (code, day)
                    current = self.structures.get(key)
                    if current is None or (
                        row.get("kl_type") == "K_DAY"
                        and current.get("kl_type") != "K_DAY"
                    ):
                        self.structures[key] = row
            except Exception:
                log.warning("上下文板块结构读取失败（同向轴缺失）")


def _get_market_snapshot() -> _MarketSnapshot:
    """进程级市场快照（TTL 内复用）；测试可用 ``_reset_market_snapshot`` 清空。"""
    global _market_snapshot, _market_snapshot_at
    now = time.monotonic()
    if (
        _market_snapshot is not None
        and now - _market_snapshot_at < _MARKET_CACHE_TTL
    ):
        return _market_snapshot
    _market_snapshot = _MarketSnapshot()
    _market_snapshot_at = now
    return _market_snapshot


def _reset_market_snapshot() -> None:
    """清空市场快照（测试/进程内数据刷新用）。"""
    global _market_snapshot, _market_snapshot_at
    _market_snapshot = None
    _market_snapshot_at = 0.0


class _ContextData:
    """一只股票的三轴取数缓存（同一 code 的几百个买卖点共享）。

    市场级数据由 :class:`_MarketSnapshot` 提供（跨 code 共享）；本类只保留
    个股级数据：``money_flow_daily`` 序列与 ``stock_industry`` 板块归属。
    每轴独立失败开放：某轴读取异常只让该轴为 ``None``，不影响其余轴。
    """

    STALE_DAYS = 10

    def __init__(
        self, code: str, dates: list[str], market: _MarketSnapshot | None = None
    ):
        self.code = str(code)
        self.dates = sorted({_ctx_day(day) for day in dates if _ctx_day(day)})
        self.start = (
            self._shift(self.dates[0], -self.STALE_DAYS) if self.dates else ""
        )
        self.end = self.dates[-1] if self.dates else ""
        self._market = market
        self._loaded = False
        self._money: list[dict] = []
        self._memberships: list[dict] = []
        self._industries: list[str] = []

    @staticmethod
    def _shift(day: str, offset: int) -> str:
        try:
            return (date.fromisoformat(day) + timedelta(days=offset)).isoformat()
        except (TypeError, ValueError):
            return day

    def _market_data(self) -> _MarketSnapshot:
        if self._market is None:
            self._market = _get_market_snapshot()
        return self._market

    def _load(self) -> None:
        if self._loaded or not self.dates:
            return
        self._loaded = True
        self._market_data()

        from .signals import kl_reader

        try:
            self._money = kl_reader.money_flow_range(
                self.code, self.start, self.end
            ) or []
        except Exception:
            log.warning("上下文资金序列读取失败（资金轴缺失）: %s", self.code)
            self._money = []

        try:
            from .stock_store import list_sector_memberships

            # 概念板块可能很多；只取前 200 条，和 Phase 4.1 同一上限。
            self._memberships = (
                list_sector_memberships([self.code], limit=200).get(self.code)
                or []
            )
        except Exception:
            log.warning("上下文板块归属读取失败（板块轴缺失）: %s", self.code)
            self._memberships = []

        # 没有 sector_map 时回退 akshare 旧行业名（按 csrc_industry 叶子名匹配）。
        if not self._memberships:
            try:
                from .bsp_store import get_industries_for_codes

                self._industries = (
                    get_industries_for_codes([self.code], limit=3).get(self.code)
                    or []
                )
            except Exception:
                log.warning("上下文行业名读取失败（板块轴缺失）: %s", self.code)
                self._industries = []

    def _money_flow(self, day: str):
        rows = [
            row
            for row in self._money
            if _ctx_day(row.get("trade_date")) <= day
        ]
        if not rows:
            return None
        row = rows[-1]
        row_day = _ctx_day(row.get("trade_date"))
        try:
            age = (date.fromisoformat(day) - date.fromisoformat(row_day)).days
        except (TypeError, ValueError):
            return None
        if age > self.STALE_DAYS:
            return None

        main_net = _ctx_num(row.get("main_net_inflow"))
        rate = _ctx_num(row.get("main_net_inflow_rate"))
        streak = _ctx_int(row.get("main_streak_days"))
        if streak is None:
            streak = self._streak(rows)
        retail = _ctx_num(row.get("retail_net_inflow"))
        if main_net is None and rate is None and streak is None and retail is None:
            return None
        return {
            "main_net": main_net,
            # 表内是百分数（11.55 = 11.55%），契约要有符号小数。
            "main_net_ratio": None if rate is None else rate / 100.0,
            "consecutive_days": streak,
            "retail_net": retail,
        }

    @staticmethod
    def _streak(rows: list[dict]) -> int | None:
        net = _ctx_num(rows[-1].get("main_net_inflow"))
        if net is None or net == 0:
            return None
        sign = 1 if net > 0 else -1
        count = 0
        for row in reversed(rows):
            value = _ctx_num(row.get("main_net_inflow"))
            if value is None or value * sign <= 0:
                break
            count += 1
        return sign * count

    def _sector_candidates(self, day: str) -> list[tuple[str, str]]:
        market = self._market_data()
        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()

        for member in self._memberships:
            daily_type = _MEMBERSHIP_TO_DAILY.get(
                str(member.get("sector_type") or "")
            )
            name = _leaf_name(member.get("sector_name"))
            if not daily_type or not name:
                continue
            series = market.sector_by_key.get((daily_type, name)) or {}
            row, row_day = _series_row(series, day, self.STALE_DAYS)
            if row is None:
                continue
            sector_code = str(row.get("sector_code") or "")
            if sector_code and sector_code not in seen:
                seen.add(sector_code)
                candidates.append((sector_code, row_day))

        if not candidates:
            for name in self._industries:
                series = market.sector_by_key.get(
                    ("csrc_industry", _leaf_name(name))
                ) or {}
                row, row_day = _series_row(series, day, self.STALE_DAYS)
                if row is None:
                    continue
                sector_code = str(row.get("sector_code") or "")
                if sector_code and sector_code not in seen:
                    seen.add(sector_code)
                    candidates.append((sector_code, row_day))
        return candidates

    def _structure_row(self, sector_code: str, day: str):
        market = self._market_data()
        series = {
            value: market.structures[(sector_code, value)]
            for code, value in market.structures
            if code == sector_code
        }
        return _series_row(series, day, self.STALE_DAYS)[0]

    def _trend_aligned(self, sector_code: str, day: str, is_buy: bool):
        row = self._structure_row(sector_code, day)
        if row is None:
            return None
        if not row.get("has_bsp"):
            return False
        sector_is_buy = row.get("bsp_is_buy")
        if sector_is_buy is None:
            return None
        if row.get("bsp_is_sure") is False:
            return False
        bsp_day = _ctx_day(row.get("bsp_date"))
        if bsp_day:
            try:
                age = (
                    date.fromisoformat(day) - date.fromisoformat(bsp_day)
                ).days
            except (TypeError, ValueError):
                age = None
            if age is not None and age > self.STALE_DAYS:
                return False
        return bool(sector_is_buy) is bool(is_buy)

    def _sector(self, day: str, is_buy: bool):
        market = self._market_data()
        candidates = self._sector_candidates(day)
        if not candidates:
            return None

        def preference(item: tuple[str, str]) -> tuple:
            sector_code, row_day = item
            verdict = market.mainline.get(day, {}).get(sector_code)
            rank = (market.sector_rank.get(row_day) or {}).get(sector_code)
            return (
                verdict == "主线",
                -(rank if rank is not None else 9.0),
                sector_code,
            )

        sector_code, row_day = max(candidates, key=preference)
        rank_pct = (market.sector_rank.get(row_day) or {}).get(sector_code)
        verdict = market.mainline.get(day, {}).get(sector_code)
        is_mainline = (verdict == "主线") if verdict is not None else None
        trend_aligned = self._trend_aligned(sector_code, day, is_buy)
        if is_mainline is None and trend_aligned is None and rank_pct is None:
            return None
        return {
            "is_mainline": is_mainline,
            "trend_aligned": trend_aligned,
            "rank_pct": rank_pct,
        }

    def _sentiment_for(self, day: str):
        market = self._market_data()
        eligible = [value for value in market.sentiment if value <= day]
        if not eligible:
            return None
        row_day = max(eligible)
        try:
            age = (date.fromisoformat(day) - date.fromisoformat(row_day)).days
        except (TypeError, ValueError):
            return None
        if age > self.STALE_DAYS:
            return None
        event = market.sentiment[row_day]
        axes = event.get("axes_json")
        axes = axes if isinstance(axes, dict) else {}
        evidence = event.get("evidence_json")
        evidence = evidence if isinstance(evidence, dict) else {}
        cycle = event.get("verdict") or axes.get("cycle")
        broken = _ctx_num(axes.get("broken_rate"))
        if broken is None:
            broken = _ctx_num(axes.get("broken_ratio"))
        if broken is None:
            broken = _ctx_num(evidence.get("broken_ratio"))
        if cycle is None and broken is None:
            return None
        return {"cycle": cycle, "broken_ratio": broken}

    def inputs(self, bsp_date, is_buy: bool):
        day = _ctx_day(bsp_date)
        if not day:
            return None, None, None
        self._load()
        return (
            self._money_flow(day),
            self._sector(day, bool(is_buy)),
            self._sentiment_for(day),
        )


def _context_inputs(code, bsp_date, is_buy, data: "_ContextData | None" = None):
    """上下文三轴取数（Phase 5 Task 5.5 的唯一接线点）。

    三轴全部来自已落库数据，**不联网**：

    - ``money_flow``：``money_flow_daily`` 序列（主力净额/占比/连续天数/散户）；
    - ``sector``：``stock_industry`` 的 sector_map 归属（``gn``↔``concept``、
      ``csrc``↔``csrc_industry``，按板块名对齐）+ ``sector_daily`` 强度分位 +
      ``prediction_event(kind='sector_mainline')`` 主线判定 +
      ``sector_structure`` 板块缠论同向；
    - ``sentiment``：``prediction_event(kind='market_sentiment')`` 的情绪周期
      与炸板率。

    历史买卖点只取 ``<= bsp_date`` 的数据（不引入未来）；市场级数据由
    ``_MarketSnapshot`` 跨 code 共享。任一轴缺失 → 该轴 ``None``，最终
    ``context_score`` 落 NULL（不写 0）。``data`` 为同一 code 的批量缓存；
    单点调用时自动新建。
    """
    if not code:
        return None, None, None
    if not isinstance(data, _ContextData) or data.code != str(code):
        data = _ContextData(str(code), [str(bsp_date)])
    return data.inputs(bsp_date, bool(is_buy))


def _context_columns(code, bsp_date, is_buy, data: "_ContextData | None" = None):
    """独立算两列 ``(context_score, context_json)``；异常只影响这两列。

    与 ``grade_score`` 完全解耦：上下文取数/评分失败时返回
    ``(None, {"error": ...})``，同一买卖点的 ``grade_score`` 照常落库，
    不阻断主链路。
    """
    try:
        money_flow, sector, sentiment = _context_inputs(
            code, bsp_date, is_buy, data=data
        )
    except Exception:
        log.exception("上下文三轴取数失败（context 两列落 NULL）: %s %s",
                      code, bsp_date)
        return None, {
            "code": None if code is None else str(code),
            "bsp_date": str(bsp_date),
            "is_buy": bool(is_buy),
            "error": "context_inputs_failed",
        }
    try:
        return compute_context_score(
            code, bsp_date, is_buy,
            money_flow=money_flow, sector=sector, sentiment=sentiment,
        )
    except Exception:
        log.exception("上下文评分失败（context 两列落 NULL）: %s %s",
                      code, bsp_date)
        return None, {
            "code": None if code is None else str(code),
            "bsp_date": str(bsp_date),
            "is_buy": bool(is_buy),
            "error": "context_score_failed",
        }


def _context_write_enabled() -> bool:
    """在线链路是否写 ``context_score``（**默认关闭**，``BSP_CONTEXT_WRITE=1`` 开启）。

    Task 5.6 守门在本机数据上判为「无法判定」（历史 BSP 无板块/情绪数据），
    计划处置是「默认不加轴 / 停止写入」。因此默认关闭；需要为将来重跑守门
    积累样本时，显式设置 ``BSP_CONTEXT_WRITE=1``（只积累、不展示、不作为
    交易证据）。回填脚本不受此开关影响。
    """
    raw = os.environ.get("BSP_CONTEXT_WRITE")
    if raw is None:
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _context_columns_live(code, bsp_date, is_buy, data=None):
    """在线链路入口：受 ``BSP_CONTEXT_WRITE`` 开关控制。"""
    if not _context_write_enabled():
        return None, {"disabled": "BSP_CONTEXT_WRITE!=1"}
    return _context_columns(code, bsp_date, is_buy, data=data)


def _extract_bsp_rows(chan: CChan, kl_type, sub_result=None,
                      code: Optional[str] = None,
                      cutoff_date: Optional[date | str] = None) -> list[tuple]:
    """bs_point_lst 当前全集 → bsp_index 行 (bsp_date, bsp_type, is_buy, price, time_key, is_sure, ladder, entry_point, entry_method, entry_level, grade_score, grade_qual, context_score, context_json)。

    **按笔去重**（chan-standard-bsp D22）：一个位置可以同时属于多个类型
    （如二买与三买B 落在同一笔），历史实现按类型展开成多行，导致绩效统计的
    分母被放大。现在每笔只写一行，`bsp_type` 取 `bsp.primary_type`——
    一个按「信号强度」固定的确定性选择。`bsp.type` 列表本身不变，仍可读全部类型。

    代价：按次要类型过滤（如按 `3b` 查一个主类型为 `2` 的点）不再命中。
    这是口径的显式取舍，已记入 bsp-index 规范的「同笔多类型按笔去重」Scenario。

    price：买点取 klu.low、卖点取 klu.high（chan-stock-manage D4 语义）。
    is_sure：确认状态推导（bsp-sure-annotation D1，水位线口径，bsp_sure.bsp_is_sure）。
    ladder：三轴阶梯（chan-bsp-ladder-change D1/D3）——sub_result 为
    (sub_bsps, sub_bs_point_lst, sub_kl) 时计算佐证轴；None = 子级别不可用
    （无子级周期 / 数据缺失 / 计算失败 / BSP_L1_PERSIST=0），佐证轴缺席。
    entry_*：介入点候选三列（chan-entry-point-candidate D6）——**WebAPI 侧调用
    共享核心**（`ChanAnalyse.BuySellPoint.BSPointList.entry_point_result`，任务 2.1
    提取的模块级函数，与内核 `_annotate_entry_point` 双链路同源），输入
    `sub_result` 的 `sub_bs_point_lst`。子级不可用时 (False, None, None)
    ——介入判定的必要条件本来就只在未确认段候选上成立，无子级即无候选。
    context_*：独立上下文轴（Phase 5 Task 5.5）——在 `grade_from_feature`
    **之后独立**计算，异常只影响这两列（`_context_columns` 内部兜底），
    同行的 `grade_score` / 三道边界不受影响。三轴取数见 `_context_inputs`
    （已接 Phase 2/3/4 落库数据）；`BSP_CONTEXT_WRITE=0` 可停写。
    """
    from ChanAnalyse.BuySellPoint.BSPointList import entry_point_result

    kl = chan[kl_type]
    bi_list = kl.bi_list
    sub_bsps, sub_bs_point_lst, sub_kl = sub_result if sub_result else (None, None, None)
    sub_kl_type = resolve_sub_level(kl_type)  # 保留：佐证轴窗口映射的级别对照
    if code is None:
        code = getattr(chan, "code", None)
    rows: list[tuple] = []
    bsp_list = kl.bs_point_lst.getSortedBspList()
    if cutoff_date is not None:
        cutoff_str = (
            cutoff_date.isoformat()[:10]
            if hasattr(cutoff_date, "isoformat")
            else str(cutoff_date)[:10]
        )
        bsp_list = [b for b in bsp_list if b.klu.time.toDateStr("-") >= cutoff_str]
    prev_close_map = build_prev_close_map(kl, kl_type)
    # 同一 code 的几百个买卖点共享一份三轴取数缓存，避免逐点开库连接。
    context_data = None
    if code and bsp_list:
        context_data = _ContextData(
            str(code),
            [bsp.klu.time.toDateStr("-") for bsp in bsp_list],
        )
    for bsp in bsp_list:
        klu = bsp.klu
        price = float(klu.low if bsp.is_buy else klu.high)
        time_key = ctime_to_str(klu.time)
        bsp_date = klu.time.toDateStr("-")
        is_sure = bsp_is_sure(bsp, kl.bs_point_lst)
        ladder = cal_ladder(
            bsp, kl.bs_point_lst,
            bi_list=bi_list, sub_bsps=sub_bsps,
            kl_type=kl_type, sub_kl_type=sub_kl_type,
            sub_bs_point_lst=sub_bs_point_lst,
            sub_kl=sub_kl,
            # T2 五轴（chan-standard-bsp2-change D1/D3）：确认轴/时间轴需要
            # 本级别笔列表，窗口与阈值配置取买/卖侧（与判据同侧规则一致）
            bi_list_ref=bi_list,
            cfg=kl.bs_point_lst.config.GetBSConfig(bool(bsp.is_buy)),
        )
        # 介入点候选（D6 双链路共用核心）：conf 取买/卖侧（与判据同侧规则
        # 一致），水位用本容器（量纲一致）。开全部 12 键开关时才可能命中；
        # 关闭时共享核心直接返回 (False, None, 0)，零额外成本。
        try:
            entry_hit, entry_method, entry_level = entry_point_result(
                bsp, sub_bs_point_lst,
                kl.bs_point_lst.config.GetBSConfig(bool(bsp.is_buy)),
                parent_lst=kl.bs_point_lst,
            )
        except Exception:
            log.exception("介入点判定失败（行落 NULL）: %s %s",
                          getattr(chan, "code", "?"), time_key)
            entry_hit, entry_method, entry_level = False, None, None
        # 用户可读分级（chan-bsp-grading）：只落稳定的分数与定性档位。
        # `advice` / `blocked_by` 是会随文案调整的句子，落库会让存量行与新
        # 文案并存，故由读取侧按当前口径现算（`bsp_grade.grade_from_feature`）。
        try:
            g = grade_from_feature(
                dict(bsp.features.items()), ladder, bool(bsp.is_buy), is_sure)
            grade_score, grade_qual = g["score"], g["grade"]
        except Exception:
            log.exception("分级推导失败（行落 NULL）: %s %s",
                          getattr(chan, "code", "?"), time_key)
            g = None
            grade_score, grade_qual = None, None
        # 涨跌停封板否决：未确认买点跌停 / 未确认卖点涨停 → 撤销 ·介 并压低强度分
        try:
            at_limit = is_bsp_at_limit(
                str(code or ""),
                klu,
                prev_close_map.get(getattr(klu, "idx", -1)),
                is_buy=bool(bsp.is_buy),
            )
            if at_limit and not is_sure:
                g, entry_hit, entry_method, entry_level = apply_limit_veto(
                    g,
                    bool(entry_hit),
                    entry_method,
                    entry_level,
                    is_buy=bool(bsp.is_buy),
                    is_sure=is_sure,
                    at_limit=True,
                )
                if g is not None:
                    grade_score, grade_qual = g["score"], g["grade"]
        except Exception:
            log.exception("涨跌停封板否决失败（保留原判定）: %s %s",
                          getattr(chan, "code", "?"), time_key)
        # 独立上下文轴（Phase 5 Task 5.5）：在 grade 之后算，内部自带异常
        # 兜底，失败只让本行 context 两列为 NULL，不影响上面的 grade_score。
        context_score, context_json = _context_columns_live(
            code, bsp_date, bool(bsp.is_buy), data=context_data)
        rows.append((bsp_date, bsp.primary_type.value, bool(bsp.is_buy),
                     price, time_key, is_sure, ladder,
                     bool(entry_hit), entry_method, entry_level,
                     grade_score, grade_qual,
                     context_score, context_json))
    return rows


def _extract_structure(chan: CChan, kl_type) -> dict:
    """已确认 bi/seg/zs 序列化几何 → chan_structure.structure JSONB（契约对齐 chan-web-viewer D2）。"""
    kl = chan[kl_type]
    return {
        "bi": _serialize_bi([bi for bi in kl.bi_list if bi.is_sure]),
        "seg": _serialize_seg([seg for seg in kl.seg_list if seg.is_sure]),
        "zs": _serialize_zs([zs for zs in kl.zs_list if zs.is_sure]),
        "seg_zs": _serialize_zs([zs for zs in kl.segzs_list if zs.is_sure]),
    }


def _compute_sub_for_l1(code: str, kl_type, autype: str, canonical: str,
                        fp: Optional[str] = None):
    """阶梯佐证轴的子级别计算（chan-bsp-ladder-change D3）。

    对有子级别的周期（30m/60m→5m、D→30m / W→D / M→W）额外计算子级别买卖点，
    供 `_extract_bsp_rows` 的佐证轴判定（L2-3 / L2-2 / L2-1）。失败（无子级 /
    DuckDB 无数据 / 计算异常 / BSP_L1_PERSIST=0）返回 None → 调用方降级不做
    佐证轴，不阻断主级别落库。

    返回 (sub_bsps, sub_bs_point_lst, sub_kl)：买卖点列表 + 子级别 CBSPointList
    + 子级别 CKLine_List（L2-1 分型档的数据源）。

    计算复用主级别的快照续算机制：优先从 chan_snapshot 恢复（快照在 PG，
    子级别该股票若有独立快照则续算，否则全量）；**只读不落库、不推游标**——
    子级别快照/游标归其自身的 recompute 周期管，佐证判定只借结果。

    子级别复权口径独立解析（D→30m 时父级 QFQ、子级 NONE），参数 ``autype``
    仅为兼容既有调用方保留，不再参与子级别读写。
    """
    if not BSP_L1_PERSIST:
        return None
    sub_kl_type = resolve_sub_level(kl_type)
    if sub_kl_type is None:
        return None
    # 子级别有自己的复权口径（D→30m：父级 QFQ，子级 NONE），不能沿用父级
    # autype，否则迁移后子级别分钟线（NONE）一条都读不到，L1 佐证轴静默失效。
    sub_autype = _default_autype(sub_kl_type)
    try:
        sub_canonical = period_of_db_name(sub_kl_type.name)
        src = source_watermark(code, sub_kl_type.name, sub_autype)
        if src is None:
            return None  # DuckDB 无子级别 K 线 → 不计算佐证轴
        expected_fp = fp if fp is not None else config_fingerprint(_make_chan_config())
        sub_cursor = _get_cursor(code, sub_kl_type.name, sub_autype)
        snapshot = None
        if sub_cursor is not None:
            if get_snapshot_fingerprint(code, sub_canonical, sub_autype) != expected_fp:
                log.info("子级别配置指纹不匹配，回退全量计算: %s %s", code, sub_canonical)
            else:
                snapshot = get_snapshot(code, sub_canonical, sub_autype)
        chan = None
        if snapshot and sub_cursor is not None:
            try:
                chan = _compute_incremental(code, sub_kl_type, sub_autype, sub_cursor, snapshot)
            except Exception:
                log.debug("子级别续算失败回退全量: %s %s", code, sub_canonical)
                chan = None
        if chan is None:
            chan = _compute_full(code, sub_kl_type, sub_autype)
        if chan is None:
            return None
        sub_kl = chan[sub_kl_type]
        sub_bs_point_lst = sub_kl.bs_point_lst
        return list(sub_bs_point_lst.getSortedBspList()), sub_bs_point_lst, sub_kl
    except Exception:
        log.exception("子级别计算失败: %s %s -> %s", code, canonical, sub_kl_type)
        return None


# ----------------------------------------------------------------------
# 单只补算（D3/D4）
# ----------------------------------------------------------------------

def _get_cursor(code: str, kl_type_db: str, autype_db: str) -> str | None:
    if not PG_DSN:
        return None
    try:
        return RecomputeCursor(PG_DSN).get(code, kl_type_db, autype_db)
    except psycopg2.Error:
        return None


def recompute_stock(
    code: str,
    period: str,
    autype: Optional[str] = None,
    force_full: bool = False,
) -> Optional[dict]:
    """补算单只 (code, kl_type, autype) 并整套替换落库。

    不做水位判断（那是 catch_up 的职责）——调用即计算+写入；force_full=True 强制
    全量重算（快照异常回退、索引被外部篡改后的收敛都走这条）。
    autype 缺省时按级别解析（分钟级 NONE、日线及以上 QFQ），不再写死 QFQ。
    返回 summary dict；该股票在 DuckDB 无数据时返回 None。
    """
    canonical, kl_type, kl_type_db = _period_vocab(period)
    if autype is None:
        autype = _default_autype(kl_type)

    if not PG_DSN:
        raise RuntimeError("PG_DSN 未配置，补算引擎需要 PostgreSQL")

    autype_db = AUTYPE[autype].name

    # 整分支 review C-1：分钟级只允许不复权（麦蕊分钟线只有 ``n``）。若 DuckDB
    # 的分钟线仍是迁移前的 ``QFQ``，键会被原样送到这里；不拦就会把
    # bsp_index/chan_structure/chan_snapshot/recompute_cursor/pattern_signal
    # 的分钟级 QFQ 行重新写回 PG，静默撤销 T12 的清理。这里让「迁移前误跑」
    # 变成可见告警而不是静默写回（上层的 list_stale_keys 也会先过滤掉这些键）。
    if kl_type.value < KL_TYPE.K_DAY.value and autype_db != AUTYPE.NONE.name:
        log.error(
            "拒绝分钟级非不复权补算：%s %s autype=%s（分钟级只允许 NONE；"
            "若分钟线仍为旧口径，请先运行 Script/migrate_minute_autype.py）",
            code,
            canonical,
            autype_db,
        )
        return None

    # exclude-st-stocks D6：入口处判定 ST（最低层兜底，单只 catch-up 与 CLI 也经此）。
    # 名称来源不可用抛 StockNameSourceUnavailable（失败关闭，不写入任何结果）。
    from . import stock_store

    if stock_store.is_st_name(stock_store.get_stock_name(code)):
        log.info("skip %s %s: ST 股票已排除", code, period)
        return None

    src = source_watermark(code, kl_type_db, autype_db)
    if src is None:
        log.info("skip %s %s: DuckDB 无 K 线", code, canonical)
        return None

    cursor = _get_cursor(code, kl_type_db, autype_db)
    # 配置指纹校验（chan-standard-bsp D11/D12）：快照只重算未确认尾部，
    # 已确认前缀里的旧口径买卖点会原样保留。切档位后必须强制全量重算，
    # 否则新旧口径会混在同一份 bsp_index 里——这是最难排查的故障形态。
    # 存量行没有指纹（None）同样视为不匹配：其口径未知，不能假定属于当前档位。
    fp = config_fingerprint(_make_chan_config())
    if not force_full and cursor is not None and get_snapshot_fingerprint(code, canonical, autype) != fp:
        log.info("配置指纹不匹配，强制全量重算: %s %s", code, canonical)
        force_full = True
    snapshot = None
    if not force_full and cursor is not None:
        snapshot = get_snapshot(code, canonical, autype)

    mode = "full"
    chan = None
    if snapshot and cursor is not None:
        try:
            chan = _compute_incremental(code, kl_type, autype, cursor, snapshot)
            mode = "incremental"
        except Exception:
            log.exception("续算失败，回退全量重算: %s %s", code, canonical)
            chan = None
    if chan is None:
        chan = _compute_full(code, kl_type, autype)
        mode = "full"

    if chan is None:
        log.info("skip %s %s: 计算无数据", code, canonical)
        return None

    # 阶梯佐证轴（chan-bsp-ladder-change D3）：主级别计算完成后，额外计算子级别
    # 买卖点全集（只读，不落库不推游标），供 ladder 落库判定共振。
    sub_result = _compute_sub_for_l1(code, kl_type, autype, canonical, fp=fp)

    cutoff = bsp_retention_cutoff()
    bsp_rows = _extract_bsp_rows(
        chan, kl_type, sub_result=sub_result, code=code, cutoff_date=cutoff
    )
    structure = _extract_structure(chan, kl_type)
    pickle_bytes = _dump_pickle_bytes(chan)

    # 游标必须至少走到快照最后一根 K 线：src 在水位查询与本次计算之间若有新 K 线
    # 落入 DuckDB，snapshot 会领先于 src；若游标仍写 src，下次续算就会把快照
    # 已有的 K 线再喂一遍（kline time err）。取两者较大值可彻底消除该窗口。
    snap_last = _snapshot_last_time(chan, kl_type)
    processed_time = max(src, snap_last) if snap_last else src

    # 事务：近 1 年窗口内增量差异同步 + 结构/快照 upsert + 推进游标（D4 层 2+3）
    conn = psycopg2.connect(PG_DSN)
    try:
        inserted = persist_full_set(
            conn,
            code=code,
            kl_type=canonical,
            autype=autype,
            bsp_rows=bsp_rows,
            structure=structure,
            pickle_bytes=pickle_bytes,
            config_fingerprint=fp,
            last_processed_time=processed_time,
            kl_type_db=kl_type_db,
            autype_db=autype_db,
            cutoff_date=cutoff,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    # 形态信号检测（chan-pattern-buy-signal D8）：批量最终化后对全量 bi_list
    # 跑 8 形态检测并落库。失败只记日志不中断主链路（形态是附加信号层）。
    # 步进模式（trigger_step）不在此列——recompute_stock 只服务批量最终化。
    try:
        from .pattern_detector import run_pattern_detection
        from .pattern_store import upsert_pattern_rows

        pattern_rows = run_pattern_detection(chan, kl_type)
        upsert_pattern_rows(code, canonical, autype, pattern_rows)
    except Exception:
        log.exception("形态检测落库失败（不影响主链路）: %s %s", code, canonical)

    log.info(
        "recompute %s %s mode=%s bsp_rows=%d cursor->%s",
        code, canonical, mode, inserted, processed_time,
    )
    return {
        "code": code,
        "kl_type": canonical,
        "autype": autype,
        "mode": mode,
        "bsp_rows": inserted,
        "cursor": processed_time,
    }


# ----------------------------------------------------------------------
# 水位补算入口（D2）：catch_up / 日终流水线（D2 日终为主）
# ----------------------------------------------------------------------

def _load_cursor_map() -> dict[tuple[str, str, str], str]:
    """一次性读回全部处理水位 {(code, kl_type_db, autype_db): last_processed_time}。"""
    if not PG_DSN:
        return {}
    conn = psycopg2.connect(PG_DSN)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT code, kl_type, autype, last_processed_time FROM recompute_cursor")
            rows = cur.fetchall()
    finally:
        conn.close()
    return {(c, k, a): t for c, k, a, t in rows}


def _period_sort_rank(period: str) -> tuple[int, str]:
    """周期依赖排序键：按 KL_TYPE 枚举值由小到大（5m→15m→30m→60m→D→W→M）。

    保证同一股票子级别先于父级别完成补算与快照刷新，避免父级
    `_compute_sub_for_l1` 读到尚未更新的子级旧快照。未知词表排在末尾。
    """
    kl = PERIOD_MAP.get(period)
    if kl is None:
        try:
            kl = KL_TYPE[period]
        except KeyError:
            return (999, str(period))
    return (kl.value, str(period))


def _is_minute_kl_name(kl_type_db: str) -> bool:
    """DuckDB 级别名是否分钟级（含秒级）；未知名字按非分钟级处理。"""
    try:
        return KL_TYPE[kl_type_db].value < KL_TYPE.K_DAY.value
    except KeyError:
        return False


def _exclude_st_keys(
    keys: list[tuple[str, str, str]],
) -> list[tuple[str, str, str]]:
    """从待补算键中剔除 ST 股票（exclude-st-stocks D6）。

    PG 不可用抛 StockNameSourceUnavailable（失败关闭——catch_up 据此不写入任何结果）。
    """
    from . import stock_store

    codes = list({code for code, _, _ in keys})
    non_st = set(stock_store.exclude_st_codes(codes))
    return [k for k in keys if k[0] in non_st]


def list_stale_keys(
    codes: Optional[list[str]] = None,
    periods: Optional[list[str]] = None,
    day: str | None = None,
    limit: int = 0,
    force: bool = False,
) -> list[tuple[str, str, str]]:
    """列出待补算键 (code, period, autype_db)。

    - 默认水位门（D2）：源水位 > 处理水位（或游标缺失）才列出；force=True 无视水位
      （范围内全部键，用于索引被篡改后的整套收敛）。
    - codes/periods：范围过滤（periods 为 bsp 词表值，D/W/M/60m/30m）
    - day：仅保留源水位日期等于该日的键（日终「当日有新增 K 线」语义）
    - limit：>0 时截断（分批跑，游标天然断点可续）
    """
    kl_filter = None
    if periods:
        kl_filter = {resolve_period(p)[2] for p in periods}

    params: list[Any] = []
    # 板块行（bk.*）与个股同表：不排除会让 catch_up 给板块跑个股补算，
    # 把板块买卖点写进 bsp_index（Phase 7 计划明令禁止）。
    where = [sector_code.exclude_sectors_sql()]
    if codes:
        ph = ", ".join(["?"] * len(codes))
        where.append(f"code IN ({ph})")
        params.extend(codes)
    if kl_filter:
        ph = ", ".join(["?"] * len(kl_filter))
        where.append(f"kl_type IN ({ph})")
        params.extend(sorted(kl_filter))
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    with KLineStore(_duckdb_path(), read_only=True) as store:
        rows = store.execute(
            f"SELECT code, kl_type, autype, max(time_key) FROM kline {where_sql} GROUP BY 1, 2, 3",
            params,
        )

    cursors = _load_cursor_map()
    stale: list[tuple[str, str, str]] = []
    rejected: list[tuple[str, str, str]] = []
    for code, kl_type_db, autype_db, src in rows:
        if day and not str(src).startswith(day):
            continue
        cur = cursors.get((code, kl_type_db, autype_db))
        if not force and cur is not None and str(src) <= str(cur):
            continue  # src <= cur：数据无变化，跳过（重复触发幂等）
        entry = (code, period_of_db_name(kl_type_db) or kl_type_db, autype_db)
        # C-1：分钟级只允许不复权。DuckDB 分钟线若仍是迁移前的 QFQ，这些键
        # 一旦进入 catch_up 就会把分钟级 QFQ 结论写回 PG（撤销 T12）。这里
        # 先剔除并给出显式 error，让「迁移前误跑」可见而不是静默写回。
        if _is_minute_kl_name(kl_type_db) and autype_db != AUTYPE.NONE.name:
            rejected.append(entry)
            continue
        stale.append(entry)

    if rejected:
        log.error(
            "跳过 %d 个分钟级非不复权键（分钟级只允许 %s；若 DuckDB 分钟线仍为旧口径，"
            "请先运行 Script/migrate_minute_autype.py）：示例 %s",
            len(rejected),
            AUTYPE.NONE.name,
            rejected[:5],
        )

    # exclude-st-stocks D6：limit 截断之前过滤 ST（保证 limit 语义是「有效键数」；
    # PG 不可用抛 StockNameSourceUnavailable，catch_up 据此失败关闭不写入任何结果）。
    stale = _exclude_st_keys(stale)
    stale.sort(key=lambda item: (item[0], _period_sort_rank(item[1]), item[2]))
    if limit and limit > 0:
        stale = stale[:limit]
    return stale


def catch_up(
    codes: Optional[list[str]] = None,
    periods: Optional[list[str]] = None,
    day: str | None = None,
    limit: int = 0,
    force: bool = False,
    progress_cb: Optional[Any] = None,
) -> dict:
    """水位补算：对 src > cur 的键逐只补算（D2，幂等可重入）。

    force=True 跳过水位门，范围内全部键整套重写（重算路径不变：有快照仍续算/异常
    回退全量；写入恒为 DELETE→INSERT 当前全集，因此即使数据无变化也收敛回全集）。

    progress_cb（chan-config-panel D8）：可选进度回调 `cb(total, done, failed)`，
    每处理完一个键调用一次。缺省 None 时行为与改造前完全一致 —— 现有调用方
    （调度、CLI、bsp router）无需改动。
    """
    if not PG_DSN:
        raise RuntimeError("PG_DSN 未配置，补算引擎需要 PostgreSQL")

    keys = list_stale_keys(codes=codes, periods=periods, day=day, limit=limit, force=force)

    done, failed = [], []
    total = len(keys)
    for code, period, autype_db in keys:
        # 键里的 autype_db 来自 DuckDB kline.autype；不是合法枚举名时交给
        # recompute_stock 按级别解析（不写死 QFQ）。
        autype = autype_db if autype_db in AUTYPE.__members__ else None
        try:
            summary = recompute_stock(code, period, autype=autype)
            if summary is not None:
                done.append(summary)
        except Exception as e:
            log.exception("catch_up 失败: %s %s", code, period)
            failed.append({"code": code, "kl_type": period, "error": str(e)})
        if progress_cb is not None:
            try:
                progress_cb(total, len(done), len(failed))
            except Exception:
                # 进度上报失败不得影响同步本身
                log.exception("进度回调失败: %s %s", code, period)

    return {
        "scanned": len(keys),
        "updated": len(done),
        "failed": failed,
        "results": done,
    }


def run_eod_pipeline(day: str | None = None, codes: Optional[list[str]] = None, limit: int = 0) -> dict:
    """日终流水线（D2：日终为主、盘中预留）：扫描当日有新增 K 线的股票执行 catch_up。

    入口选择（bsp-page-change 3.7）：服务内日终调度为主（app.py _bsp_scheduler 每日
    BSP_EOD_AT 触发），本函数同时是 CLI 入口（`python -m WebAPI.incremental_engine --eod`），
    便于 cron 兜底与离线验证；两入口共用同一实现，天然幂等。
    """
    import datetime as _dt

    if not day:
        day = _dt.datetime.now().strftime("%Y-%m-%d")
    log.info("eod pipeline start day=%s", day)
    result = catch_up(codes=codes, day=day, limit=limit)
    log.info("eod pipeline done day=%s updated=%d", day, result["updated"])
    return result


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------

def _parse_args(argv):
    p = argparse.ArgumentParser(description="买卖点补算引擎（方案 C 水位驱动）")
    p.add_argument("--catch-up", action="store_true", help="水位补算（src>cur 的键）")
    p.add_argument("--eod", action="store_true", help="日终流水线（当日新增 K 线股票的 catch_up）")
    p.add_argument("--codes", default="", help="逗号分隔股票代码（默认全部）")
    p.add_argument("--periods", default="", help="逗号分隔周期（D,W,M,60m,30m；默认全部）")
    p.add_argument("--day", default="", help="YYYY-MM-DD（--eod 默认今天；--catch-up 作过滤）")
    p.add_argument("--limit", type=int, default=0, help="本批最多处理键数（0=不限）")
    p.add_argument("--force", action="store_true", help="跳过水位门，范围内全部整套重写")
    p.add_argument("--prune", action="store_true", help="清理 bsp_index 中早于保留窗口的过期数据")
    p.add_argument("--retention-days", type=int, default=None, help="保留天数（默认读 BSP_RETENTION_DAYS=365）")
    return p.parse_args(argv)


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    codes = [c.strip() for c in args.codes.split(",") if c.strip()] or None
    periods = [s.strip() for s in args.periods.split(",") if s.strip()] or None
    day = args.day or None

    if args.prune:
        res = prune_expired_bsp_index(as_of=day, days=args.retention_days)
        print(
            f"pruned cutoff={res['cutoff_date']} deleted={res['deleted']} batches={res['batches']}"
        )
        return 0
    if args.eod:
        result = run_eod_pipeline(day=day, codes=codes, limit=args.limit)
    elif args.catch_up:
        result = catch_up(codes=codes, periods=periods, day=day, limit=args.limit, force=args.force)
    else:
        print("需指定 --catch-up、--eod 或 --prune（--help 查看用法）")
        return 2

    print(f"scanned={result['scanned']} updated={result['updated']} failed={len(result['failed'])}")
    for r in result["results"]:
        print(f"  {r['code']} {r['kl_type']} mode={r['mode']} rows={r['bsp_rows']} cursor={r['cursor']}")
    for f in result["failed"]:
        print(f"  FAILED {f['code']} {f['kl_type']}: {f['error']}")
    return 0 if not result["failed"] else 1


if __name__ == "__main__":
    sys.exit(main())
