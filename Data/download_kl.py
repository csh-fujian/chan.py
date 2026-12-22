# -*- coding: utf-8 -*-
"""
K 线灌数脚本：从数据源（默认麦蕊，BaoStock 为备份源）拉取原始 K 线 → 校验 → 幂等写入本地 DuckDB。

职责（对应 openspec 变更 persist-kl-to-duckdb）：
- 数据源可选：``--source mairui``（默认，主源）/ ``--source baostock``（备份源）；
  配置文件亦可用 ``source`` 字段指定，命令行优先。
- 默认增量：断点 = 表内 max(time_key)，回看 N 个交易日自愈，二次运行只补尾部、无重复。
- 已是最新则跳过：库内水位已覆盖「按交易日历推算、此刻本应存在的最新 K 线」时
  直接跳过、不发请求，避免重复拉同一段数据触发数据源限频（见 --force / --bar-lag-minutes）。
- --full：全量重刷（先清空该 code/kl_type/autype 再重拉）。
- --begin/--end：区间重刷（只动 [begin, end]，其余历史不变）。指定任一端即进入该模式，
  不再走增量续拉：先按子区间删除旧行再重写（删除发生在该子区间拉取成功之后），
  使本地与数据源对齐；begin 缺省取库内最早一行，end 缺省取今天。
- 首次全历史回填分批（按 chunk-days 分块），中断后重启自动从已入库最新 K 线续传。
- 数据校验：OHLC 非法 / 时间乱序拒绝，异常跳变告警但保留。
- 缺口检测：按 PG/麦蕊交易日历（回退 exchange_calendars XSHG）检测日线缺失交易日。

用法示例：
    python Data/download_kl.py --code sz.000001 --kl-type K_DAY            # 默认麦蕊
    python Data/download_kl.py --code sz.000001 --kl-type K_DAY --source baostock
    python Data/download_kl.py --code sz.000001 --kl-type K_DAY --full
    python Data/download_kl.py --code sz.000001 --kl-type K_DAY --begin 2024-01-01 --end 2024-06-30
    python Data/download_kl.py --code sz.000001 --kl-type K_DAY --force   # 强制请求
"""

import argparse
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

import pandas as pd

from ChanAnalyse.Common.CEnum import KL_TYPE, autype_for
from ChanAnalyse.Common.func_util import index_display_name, is_index_code
from ChanAnalyse.DataAPI.IngestUtil import (
    DEFAULT_BAR_LAG_MINUTES,
    DEFAULT_SOURCE,
    DEFAULT_STALE_HOURS,
    EARLIEST,
    LEGACY_SOURCE,
    LOOKBACK_SESSIONS,
    SUPPORTED_SOURCES,
    expected_latest_time_key,
    get_calendar,
    iter_ingest_jobs,
    klu_to_row,
    load_config,
    normalize_source,
    parse_autype,
    parse_kl_type,
    resolve_source,
    source_supports_index_intraday,
    validate,
)
from ChanAnalyse.DataAPI.KLineStore import KLineStore, DEFAULT_DB_PATH

log = logging.getLogger("download_kl")

# BaoStock 免费接口默认请求间隔（秒）。全量灌数每股一次请求，串行 sleep 避免触发限频。
# 0.5s（≈2 QPS）为稳妥值；更保守可 --sleep 1.0。
DEFAULT_REQUEST_INTERVAL = 0.5

# ---- 麦蕊并发（钻石版 6000 次/分钟）----
# 一个任务 = 一个 (code, kl_type, autype) 拉取。网络 I/O 由线程池并发，
# MairuiClient 内部再用线程安全的全局均匀限速器控制总请求速率。
# 默认 64 个在途任务 + 90 QPS（5400/分钟，留 10% 余量）；可用 --workers /
# --max-qps 或 MAIRUI_WORKERS / MAIRUI_MAX_QPS 覆盖。BaoStock 备份源保持串行。
DEFAULT_MAIRUI_WORKERS = 64
MAX_MAIRUI_WORKERS = 256
MAIRUI_WORKERS_ENV = "MAIRUI_WORKERS"

# ---- 失败退避 / 重试 / 会话重连 ----
# 背景：2026-09-21 批量灌数在 21:16:03 被 BaoStock 掐断连接后，脚本对剩余
# 2 万+ 条任务零等待连打，11 秒内产生 20437 条秒失败。故失败路径必须：
#   1) 单次拉取指数退避重试，每次重试前重登会话（连接被掐断的主恢复手段）
#   2) 批量循环里失败任务同样退避，禁止秒级空转
#   3) 连续失败到阈值直接中止批量（幂等，重跑同一条命令即续跑）
DEFAULT_RETRY_ATTEMPTS = 3       # 单个 [begin,end] 拉取失败后的重试次数（不含首次）
BACKOFF_BASE_SECONDS = 5.0       # 首次退避时长
BACKOFF_MAX_SECONDS = 60.0       # 退避时长上限
SESSION_RESET_AFTER = 3          # 连续失败任务数达到该值 → 重登 BaoStock 会话
ABORT_AFTER = 10                 # 连续失败任务数达到该值 → 中止批量（避免空转烧完配置）

# 这类错误重试也不会成功（数据本身不存在），直接失败，不浪费退避时间。
# 按数据源区分：BaoStock 的「指数无分钟线」语义不适用于麦蕊（麦蕊支持指数分钟）。
NON_RETRYABLE_MARKERS = ("指数是没有分钟级别数据",)          # BaoStock 专用
# 缺证书 / MairuiError 的永久错误码（消息里带 retryable=False）：重试无意义
MAIRUI_NON_RETRYABLE_MARKERS = ("麦蕊数据源需要环境变量", "retryable=False")


def non_retryable_markers(source) -> tuple:
    """返回该数据源的「不可重试」错误标记。"""
    if normalize_source(source) == "baostock":
        return NON_RETRYABLE_MARKERS
    return MAIRUI_NON_RETRYABLE_MARKERS


class BatchAborted(RuntimeError):
    """连续失败过多而主动中止批量灌数。

    results 携带中止前的逐条结果；入库幂等，重跑同一条命令即从断点续传。
    """

    def __init__(self, message: str, results: dict):
        super().__init__(message)
        self.results = results


# ---------------------------------------------------------------------------
# PG stock 主数据同步（灌数后的交互层索引）
# ---------------------------------------------------------------------------
# K 线页搜索下拉走 GET /api/stocks → stock_store.list_stocks()（读 PG stock 表），
# 而灌数只写 DuckDB。新灌的标的若不进 PG，DuckDB 能算出 K 线但搜索搜不到。
# 故每个任务完成后补一次「只建不覆盖」的主数据同步。
def sync_pg_stock_master(code, kl_type_name, autype_name) -> None:
    """把单个标的补建进 PG stock 表并并集更新级别；PG 不可用时静默跳过。

    失败只记 warning：PG 是交互层索引，DuckDB 才是数据本体，
    不应因 PG 不可达而让整批灌数失败（与 /api/klines「PG 故障不影响计算」取向一致）。
    PG_DSN 设为 none/off/0 时显式关闭同步（纯 DuckDB 灌数场景）。
    """
    dsn = os.environ.get("PG_DSN", "").strip()
    if not dsn or dsn.lower() in ("none", "off", "0"):
        log.debug("[%s] 跳过 PG 同步（未配置或已禁用 PG_DSN）", code)
        return
    try:
        from WebAPI import stock_store
    except Exception as e:  # 后端依赖缺失（如未装 psycopg2）
        log.debug("[%s] 跳过 PG 同步（导入失败）：%s", code, e)
        return
    try:
        is_idx = stock_store.is_index_code(code)
        board = stock_store.INDEX_BOARD if is_idx else ""
        name = index_display_name(code) if is_idx else ""
        exchange = (
            {"sh": "上交所", "sz": "深交所", "bj": "北交所"}.get(
                code.split(".", 1)[0].lower(), ""
            )
            if is_idx
            else ""
        )
        outcome = stock_store.ensure_stock_row(
            code=code,
            name=name,
            exchange=exchange,
            board=board,
            overwrite_name=is_idx and bool(name),
        )
        if outcome == "no-pg":
            log.debug("[%s] 跳过 PG 同步（PG 不可达）", code)
            return
        stock_store.sync_kl_types(code, [kl_type_name], [autype_name])
        log.debug("[%s] PG stock 主数据已同步（%s）", code, outcome)
    except Exception as e:
        log.warning("[%s] PG stock 主数据同步失败（不影响灌数）：%s", code, e)


# ---------------------------------------------------------------------------
# 拉取：按 source 分派（mairui 主源 / baostock 备份源）
# ---------------------------------------------------------------------------
def _source_api_class(source):
    """返回该数据源的适配器类（惰性导入，便于测试替换）。"""
    if normalize_source(source) == "mairui":
        from ChanAnalyse.DataAPI.MairuiAPI import CMairui

        return CMairui
    from ChanAnalyse.DataAPI.BaoStockAPI import CBaoStock

    return CBaoStock


#: 麦蕊内层重试次数：灌数只保留外层 ``fetch_with_retry`` 的退避与连续失败统计，
#: 否则内外两层叠加，单个分块最坏 4×4=16 次请求、约 175s 退避（整分支 review I-5）。
MAIRUI_INNER_RETRIES = 0


def init_source(source, *, max_qps=None):
    """按数据源初始化（麦蕊把内层重试设为 0，统一交给外层）。"""
    api_cls = _source_api_class(source)
    if normalize_source(source) == "mairui":
        api_cls.do_init(retries=MAIRUI_INNER_RETRIES, max_qps=max_qps)
    else:
        api_cls.do_init()
    return api_cls


def fetch_baostock(code, k_type, autype, begin, end):
    """BaoStock 拉取 [begin, end] 区间的 K 线，返回 CKLine_Unit 列表。

    repair_bad_ohlc=True：BaoStock 指数历史数据存在 OHLC 自相矛盾的脏行
    （如上证 1991-05、深证成指 2016 年多行），严格模式会在 CKLine_Unit.check()
    直接抛异常导致整段拉取失败。灌数时按 min/max 修正后入库。
    """
    from ChanAnalyse.DataAPI.BaoStockAPI import CBaoStock

    api = CBaoStock(code=code, k_type=k_type, begin_date=begin, end_date=end, autype=autype,
                    repair_bad_ohlc=True)
    return list(api.get_kl_data())


def fetch_mairui(code, k_type, autype, begin, end):
    """麦蕊（Mairui）拉取 [begin, end] 区间的 K 线，返回 CKLine_Unit 列表。

    传输层/接口错误以 ``MairuiError`` 上抛，由 ``fetch_with_retry`` 退避重试；
    行级坏行仍由适配器逐行跳过。分钟级麦蕊只有不复权数据，适配器内部强制 ``n``，
    忽略传入的 autype。
    """
    from ChanAnalyse.DataAPI.MairuiAPI import CMairui

    api = CMairui(code=code, k_type=k_type, begin_date=begin, end_date=end, autype=autype)
    return list(api.get_kl_data())


def fetch_klus(source, code, k_type, autype, begin, end):
    """按 ``source`` 分派拉取：mairui → CMairui，baostock → CBaoStock。"""
    if normalize_source(source) == "mairui":
        return fetch_mairui(code, k_type, autype, begin, end)
    # 走模块级名字查找：保留调试脚本替换 dk.fetch_baostock 的能力
    return fetch_baostock(code, k_type, autype, begin, end)


def relogin(reason: str) -> None:
    """强制重新登录 BaoStock 会话。

    连接被服务端掐断时 CBaoStock.is_connect 仍为真，do_init 不会重登，
    所以这里必须先置 None 再登录，并校验登录返回码。
    """
    from ChanAnalyse.DataAPI.BaoStockAPI import CBaoStock

    try:
        CBaoStock.do_close()  # 登出已失效的连接可能直接抛错，忽略即可
    except Exception as e:
        log.debug("登出旧会话失败（忽略）: %s", e)
    CBaoStock.is_connect = None
    CBaoStock.do_init()
    resp = CBaoStock.is_connect
    if resp is None or str(getattr(resp, "error_code", "0")) != "0":
        raise RuntimeError(
            "重新登录 BaoStock 失败: %s" % getattr(resp, "error_msg", resp)
        )
    log.info("已重新登录 BaoStock 会话（%s）", reason)


def relogin_mairui(reason: str) -> None:
    """重连麦蕊共享客户端：证书/重试设置未变时复用，不重建（I-5）。

    麦蕊无会话概念；外层每次重试都重建客户端会重置限速状态、放大请求数。
    """
    from ChanAnalyse.DataAPI.MairuiAPI import CMairui

    if CMairui.relogin():
        log.info("已重建麦蕊客户端（%s）", reason)
    else:
        log.debug("麦蕊证书未变，复用现有客户端（%s）", reason)


def relogin_for(source, reason: str) -> None:
    """按 ``source`` 分派「重连」：baostock 重登会话，mairui 复用/重建客户端。"""
    if normalize_source(source) == "mairui":
        relogin_mairui(reason)
    else:
        # 模块级名字查找：保留调试脚本替换 dk.relogin 的能力
        relogin(reason)


def fetch_with_retry(code, k_type, autype, begin, end, *, source=None,
                     retries=DEFAULT_RETRY_ATTEMPTS):
    """按 source 拉取 [begin, end]，失败按指数退避重试，每次重试前重连数据源。

    ``source`` 缺省为 ``LEGACY_SOURCE``（BaoStock），仅为兼容既有调用；
    生产路径（``ingest``）总是显式传入。

    麦蕊（I-5）：内层重试固定为 0，本函数是唯一的退避层——单个分块最坏
    就是本层的 ``retries+1`` 次请求，不会内外两层叠加成 16 次。

    重试耗尽后抛出最后一次异常，由调用方决定记录还是中止。
    """
    src = resolve_source(source, default=LEGACY_SOURCE)
    if normalize_source(src) == "mairui":
        # 幂等：已按 0 建好的共享客户端直接复用。证书缺失等失败留给 fetch_klus
        # 抛出（保持原有异常语义与不可重试标记的判定顺序）。
        try:
            _source_api_class(src).do_init(retries=MAIRUI_INNER_RETRIES)
        except Exception as exc:
            log.debug("麦蕊客户端预初始化失败（交由拉取阶段报错）：%s", exc)
    markers = non_retryable_markers(src)
    delay = BACKOFF_BASE_SECONDS
    last_err = None
    for attempt in range(retries + 1):
        try:
            return fetch_klus(src, code, k_type, autype, begin, end)
        except Exception as e:
            last_err = e
            msg = str(e)
            # MairuiError 自带 retryable 标记：永久错误（证书/未开通等）直接失败，
            # 与标记文本判定并行（不同适配器的异常形状可能不同）。
            permanent = getattr(e, "retryable", True) is False
            if attempt >= retries or permanent or any(m in msg for m in markers):
                break
            wait = min(delay, BACKOFF_MAX_SECONDS)
            log.warning(
                "[%s/%s] %s~%s 拉取失败（第 %d/%d 次），%.0fs 后重试并重连（%s）：%s",
                code, k_type.name, begin, end, attempt + 1, retries, wait, src, msg,
            )
            time.sleep(wait)
            delay = min(delay * 2, BACKOFF_MAX_SECONDS)
            try:
                relogin_for(src, "%s/%s 第 %d 次重试" % (code, k_type.name, attempt + 1))
            except Exception as re_err:
                log.warning("重连数据源失败（继续重试）：%s", re_err)
    raise last_err


# ---------------------------------------------------------------------------
# 缺口检测（仅日线及以上有意义）
# ---------------------------------------------------------------------------
def detect_gaps(store: KLineStore, code, kl_type, autype, cal):
    """返回 [begin, end] 范围内缺失的交易日列表（按交易日历判定，节假日不误判）。

    交易日历起点由 PG 日历数据决定（``trade_calendar.EARLIEST_BACKFILL_YEAR=2005``
    起逐年回填；接口不可用时回退 ``exchange_calendars`` 的 XSHG）。早于日历首日的
    历史（如上证指数 1990 年起的日线）无法判定交易日，故把区间左端裁到日历首个
    session，避免 ``sessions_in_range`` 抛 DateOutOfBounds。
    """
    if kl_type.value < KL_TYPE.K_DAY.value:
        return []  # 分钟级不做「交易日」缺口检测
    df = store.query(code, kl_type.name, autype.name)
    if df.empty:
        return []
    dates = pd.DatetimeIndex(pd.to_datetime(df["time_key"].str[:10]).unique())
    start, end = dates.min(), dates.max()
    first_session = cal.first_session if hasattr(cal, "first_session") else None
    if first_session is not None and start < first_session:
        start = first_session   # 日历不可覆盖的更早期历史不参与判定
    if start > end:
        return []
    sessions = cal.sessions_in_range(start, end)
    missing = sessions.difference(dates)
    return [d.strftime("%Y-%m-%d") for d in missing]


def warn_gaps(store: KLineStore, code, kl_type, autype, cal) -> None:
    """检测并告警缺失交易日（同一 (code, kl_type, autype) 只查一次库）。"""
    gaps = detect_gaps(store, code, kl_type, autype, cal)
    if gaps:
        log.warning("[%s] 检测到 %d 个缺失交易日：%s", code, len(gaps), gaps[:10])


# ---------------------------------------------------------------------------
# 断点与分块
# ---------------------------------------------------------------------------
def session_lookback(time_key: str, n: int, cal) -> str:
    """返回 time_key 往前 n 个交易日（无日历则原样返回日期部分）。"""
    d = time_key[:10]
    if cal is None:
        return d
    try:
        back = cal.session_offset(pd.Timestamp(d), -n)
        return back.strftime("%Y-%m-%d")
    except Exception:
        return d


def chunk_range(start: str, stop: str, chunk_days):
    """把 [start, stop] 切成 (begin, end) 分块；chunk_days 为 None 则整段一次。"""
    if chunk_days is None:
        yield start, stop
        return
    cur = pd.Timestamp(start)
    end_ts = pd.Timestamp(stop)
    while cur <= end_ts:
        nxt = cur + pd.Timedelta(days=chunk_days)
        yield cur.strftime("%Y-%m-%d"), min(nxt, end_ts).strftime("%Y-%m-%d")
        cur = nxt + pd.Timedelta(days=1)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def ingest(code, k_type, autype, store: KLineStore, *, begin=None, end=None,
           full=False, chunk_days=None, cal=None, check_gaps=False,
           sleep=0.0, manage_auth=True, retries=DEFAULT_RETRY_ATTEMPTS,
           skip_fresh=True, bar_lag_minutes=DEFAULT_BAR_LAG_MINUTES,
           now=None, stats=None, source=None):
    """灌数主流程，返回写入行数。

    三种模式（优先级从高到低）：
    - full=True：全量重刷，先清空该 (code, kl_type, autype) 全部行，再从 begin/EARLIEST 拉到 end/今天；
      麦蕊（mairui）的清空推迟到首个成功分块之后，避免一次网络故障抹掉历史；
    - 指定 begin 或 end：区间重刷，只处理 [begin/EARLIEST, end/今天]，按子区间删除旧行后重写；
    - 都不指定：增量续拉，水位已覆盖「此刻本应存在的最新 K 线」时直接跳过、不请求接口。

    source: 数据源（mairui/baostock）；缺省为 LEGACY_SOURCE（BaoStock），
        仅为兼容既有调用，命令行/批量灌数总是显式传入。
    sleep: 每次接口请求之间的间隔秒数（BaoStock 限频保护），<=0 则不额外等待。
    manage_auth: 是否在本函数内 do_init/do_close；批量灌数由外层登录一次复用。
    retries: 单次拉取失败的重试次数（指数退避 + 重连数据源），见 fetch_with_retry。
    skip_fresh: 库内水位已覆盖「此刻本应存在的最新 K 线」时不请求接口（返回 0），
        避免重复拉同一段数据触发限频。区间重刷（指定 --begin/--end）时该判定不生效。
    bar_lag_minutes: 判定「本应存在」时对 now 回拨的分钟数（数据发布延迟），
        见 IngestUtil.expected_latest_time_key。
    now: 判定用的当前时间（缺省取系统时间），仅便于测试注入。
    stats: 可选 dict 出参，回填 {"skipped": bool, "range_refresh": bool,
        "watermark": str|None, "expected": str|None}；--full + mairui 时另含
        {"empty_chunks": int, "post_clear_failed_chunks": int}（清空后未写入的
        分块数，I-2）。
    """
    src = resolve_source(source, default=LEGACY_SOURCE)
    kt_name, au_name = k_type.name, autype.name
    wm = store.max_time_key(code, kt_name, au_name)

    stop = end or date.today().strftime("%Y-%m-%d")
    refresh = False   # 区间重刷：拉到的子区间先把旧行删掉再写（镜像数据源）
    pending_full_clear = False  # --full + mairui：首个成功分块后再清空

    if full:
        start = begin or EARLIEST
        if src == "mairui":
            # 麦蕊在入口先不清库：等首个分块真正拉到有效数据再清空。否则一次网络
            # 故障（或证书缺失）就会抹掉该键全部历史，且命令表面成功。
            pending_full_clear = True
            log.info("--full（mairui）：首个成功分块后再清空 %s/%s/%s，避免失败抹掉历史",
                     code, kt_name, au_name)
        else:
            deleted = store.delete(code, kt_name, au_name)
            log.info("--full：清空 %s/%s/%s 已有 %d 行", code, kt_name, au_name, deleted)
    elif begin is not None or end is not None:
        # 显式区间重刷：只动 [start, stop]，其余历史不变（与 --full 的全清区分）。
        # start 缺省取库内最早一行（区间只覆盖已有历史），库内为空时才退到 EARLIEST。
        # min_time_key 是完整的 "YYYY-MM-DD HH:MM:SS"，而接口只要日期，故取日期部分。
        start = begin
        if start is None:
            earliest = store.min_time_key(code, kt_name, au_name)
            start = earliest[:10] if earliest else EARLIEST
        if start > stop:
            log.warning("[%s] %s/%s 区间为空（起始 %s 晚于结束 %s），无操作",
                        code, kt_name, au_name, start, stop)
            if stats is not None:
                stats.update(skipped=False, watermark=wm, expected=None, range_refresh=False)
            return 0
        refresh = True
        log.info("[%s] %s/%s 区间重刷 [%s, %s]：先按子区间删除旧行再重写，其余历史不变",
                 code, kt_name, au_name, start, stop)
    elif wm is None:
        start = begin or EARLIEST
    else:
        expected = None
        if skip_fresh:
            expected = expected_latest_time_key(
                k_type, cal, now=now, lag_minutes=bar_lag_minutes
            )
        if expected is not None and wm >= expected:
            # 已是最新：直接返回，不登录、不发请求（重复请求同一段数据会触发限频）
            log.info("[%s] %s/%s 水位 %s 已覆盖应有最新 K 线 %s，跳过接口请求",
                     code, kt_name, au_name, wm, expected)
            if stats is not None:
                stats.update(skipped=True, watermark=wm, expected=expected)
            if check_gaps and cal is not None:
                warn_gaps(store, code, k_type, autype, cal)
            return 0
        start = session_lookback(wm, LOOKBACK_SESSIONS, cal)

    if stats is not None:
        stats.update(skipped=False, watermark=wm, expected=None, range_refresh=refresh)

    api_cls = _source_api_class(src)

    total = 0
    # I-2：全量 + 麦蕊时，首块成功会清空全表；清空后仍为空/失败的分块必须可见，
    # 否则「旧历史已删、新数据没写」会静默留下历史空洞。
    full_cleared = False
    empty_chunks = 0      # 清空后返回空的分块数
    failed_chunks = 0     # 清空后拉取失败的分块数
    if manage_auth:
        init_source(src)
    try:
        for c_begin, c_end in chunk_range(start, stop, chunk_days):
            try:
                klus = fetch_with_retry(code, k_type, autype, c_begin, c_end,
                                        source=src, retries=retries)
            except Exception:
                if full and src == "mairui" and full_cleared:
                    failed_chunks += 1
                    log.error(
                        "[%s] 麦蕊全量模式在清空后中断：%s-%s 拉取失败，"
                        "库内仅保留此前已写入的分块（本块及后续块缺失）",
                        code, c_begin, c_end,
                    )
                    if stats is not None:
                        stats["post_clear_failed_chunks"] = failed_chunks
                raise
            if not klus:
                # 数据源已答复该子区间无数据：区间重刷下同步删掉本地旧行（镜像数据源）。
                # 麦蕊仍可能因非数组响应等失败开放而返回空，无法与「确实无数据」区分；
                # 这里不删本地行（失败开放优先），避免一次异常抹掉历史。
                if refresh and src == "mairui":
                    log.warning(
                        "[%s] %s-%s 麦蕊返回空结果（可能失败开放），"
                        "保留本地旧行（不删除）", code, c_begin, c_end,
                    )
                elif refresh:
                    removed = store.delete(code, kt_name, au_name, c_begin, c_end)
                    if removed:
                        log.warning("[%s] %s-%s 数据源无数据，删除本地 %d 行",
                                    code, c_begin, c_end, removed)
                elif full and src == "mairui" and full_cleared:
                    # 全量模式：旧历史已被首块清空，本块又没写任何数据 → 空洞。
                    empty_chunks += 1
                    log.warning(
                        "[%s] 麦蕊全量模式：%s-%s 返回空结果，但旧历史已被首块清空"
                        "（该分块不会写入任何数据）", code, c_begin, c_end,
                    )
                # 空结果也按间隔限速，避免无数据时秒级连打
                if sleep > 0:
                    time.sleep(sleep)
                continue
            df = pd.DataFrame(
                [klu_to_row(k, code, k_type, autype, source=src) for k in klus]
            )
            valid, rejected, warns = validate(df)
            for w in warns:
                log.warning("[%s] %s", code, w)
            if rejected:
                log.warning("[%s] 拒绝 %d 行非法数据", code, rejected)
            if pending_full_clear and not valid.empty:
                # 首个分块确有有效数据：此时才清空旧历史（删除在拉取成功之后）
                deleted = store.delete(code, kt_name, au_name)
                log.info("--full（mairui）：首个成功分块已到达，清空 %s/%s/%s 已有 %d 行",
                         code, kt_name, au_name, deleted)
                pending_full_clear = False
                full_cleared = True
            # 删除放在拉取成功之后：拉取失败（异常）不会丢数据，只有数据源已答复的子区间才删
            removed = store.delete(code, kt_name, au_name, c_begin, c_end) if refresh else 0
            if not valid.empty:
                store.upsert(valid)
                total += len(valid)
            log.info("[%s] %s-%s 拉取 %d 写入 %d%s", code, c_begin, c_end, len(klus), len(valid),
                     "（区间重刷，删除旧行 %d）" % removed if refresh else "")
            if sleep > 0:
                time.sleep(sleep)
    finally:
        if manage_auth:
            api_cls.do_close()

    if pending_full_clear:
        log.warning("[%s] --full（mairui）未获得任何有效数据，保留库内旧行（未清空）", code)

    if full and src == "mairui":
        if stats is not None:
            stats["empty_chunks"] = empty_chunks
            stats["post_clear_failed_chunks"] = failed_chunks
        if empty_chunks or failed_chunks:
            log.warning(
                "[%s] --full（mairui）汇总：清空旧历史后 %d 个分块返回空、%d 个分块失败，"
                "库内可能存在历史空洞，请对账后重跑", code, empty_chunks, failed_chunks,
            )

    if check_gaps and cal is not None:
        warn_gaps(store, code, k_type, autype, cal)
    return total


# ---------------------------------------------------------------------------
# 配置驱动批量灌数 + 可观测
# ---------------------------------------------------------------------------
def _resolve_mairui_workers(cfg: dict, src: str) -> int:
    """解析批量并发数；BaoStock 备份源强制串行（会话/限频不适合并发）。"""
    if normalize_source(src) != "mairui":
        return 1
    raw = cfg.get("workers")
    if raw is None:
        raw = os.environ.get(MAIRUI_WORKERS_ENV, DEFAULT_MAIRUI_WORKERS)
    try:
        workers = int(raw)
    except (TypeError, ValueError):
        log.warning("workers 不是整数（%r），回退默认 %d", raw, DEFAULT_MAIRUI_WORKERS)
        return DEFAULT_MAIRUI_WORKERS
    if workers > MAX_MAIRUI_WORKERS:
        log.warning("workers=%d 超过上限 %d，按上限执行", workers, MAX_MAIRUI_WORKERS)
        workers = MAX_MAIRUI_WORKERS
    return max(1, workers)


class _IngestBatchState:
    """并发/串行共享的批量状态：结果、连续失败退避、中止信号。"""

    def __init__(self, results: dict, abort_after: int, src: str):
        self.results = results
        self.abort_after = abort_after
        self.src = src
        self.lock = threading.Lock()
        self.fail_streak = 0
        self.backoff_level = 0
        self.abort = threading.Event()

    def on_success(self, key, result):
        with self.lock:
            self.results[key] = result
            self.fail_streak = 0
            self.backoff_level = 0

    def on_failure(self, key, code, kt, au, exc):
        with self.lock:
            self.results[key] = {"status": "failed", "error": str(exc)}
            self.fail_streak += 1
            self.backoff_level += 1
            fail_streak = self.fail_streak
            backoff_level = self.backoff_level
        log.error("[%s/%s/%s] 失败：%s", code, kt.name, au.name, exc)
        # 失败也要退避：连接失效时剩余任务会以千级 QPS 秒失败
        wait = min(
            BACKOFF_BASE_SECONDS * (2 ** (backoff_level - 1)),
            BACKOFF_MAX_SECONDS,
        )
        log.warning("连续失败 %d 次，退避 %.0fs 后继续", fail_streak, wait)
        time.sleep(wait)
        if backoff_level >= SESSION_RESET_AFTER:
            try:
                relogin_for(self.src, "连续失败 %d 次" % fail_streak)
                with self.lock:
                    self.backoff_level = 0
            except Exception as re_err:
                log.error("重连数据源失败：%s", re_err)
        if fail_streak >= self.abort_after:
            self.abort.set()


def _ingest_one_job(code, kt, au, *, cfg, src, db_path, cal, sleep, retries,
                    skip_fresh, bar_lag_minutes):
    """处理单个 (code, kl_type, autype) 任务；返回 (key, result)。"""
    key = (code, kt.name, au.name)
    job_stats = {}
    # 每个任务单独开合连接：DuckDB 的读写锁是「读写互斥」（read_only
    # 连接也一样打不开），整批持锁会让后端在整个灌数期间读不到数据。
    with KLineStore(db_path) as store:
        n = ingest(
            code, kt, au, store,
            begin=cfg.get("begin"), end=cfg.get("end"),
            full=cfg.get("full", False),
            chunk_days=cfg.get("chunk_days"),
            cal=cal,
            check_gaps=cfg.get("check_gaps", False),
            sleep=sleep,
            manage_auth=False,
            retries=retries,
            skip_fresh=skip_fresh,
            bar_lag_minutes=bar_lag_minutes,
            stats=job_stats,
            source=src,
        )
    if job_stats.get("skipped"):
        # 已是最新：不算失败（本身就没发请求）
        result = {"status": "skipped", "rows": 0}
    else:
        result = {"status": "ok", "rows": n}
        log.info("[%s] 完成，写入 %d 行", code, n)
    # 新增/更新的标的同步进 PG stock 表，K 线页搜索下拉才能搜到。
    # 失败不影响灌数结果（PG 只是交互层的索引，DuckDB 才是数据本体）。
    sync_pg_stock_master(code, kt.name, au.name)
    return key, result


def _process_job(job, *, state, cfg, src, db_path, cal, sleep, retries,
                 skip_fresh, bar_lag_minutes):
    if state.abort.is_set():
        return
    code, kt, au = job
    key = (code, kt.name, au.name)
    try:
        key, result = _ingest_one_job(
            code, kt, au, cfg=cfg, src=src, db_path=db_path, cal=cal, sleep=sleep,
            retries=retries, skip_fresh=skip_fresh, bar_lag_minutes=bar_lag_minutes,
        )
    except Exception as exc:  # noqa: BLE001 - 每条目失败隔离
        state.on_failure(key, code, kt, au, exc)
        return
    state.on_success(key, result)


def ingest_from_config(cfg: dict) -> dict:
    """按配置文件批量灌数，逐条目失败隔离，返回每条目结果。

    数据源取 ``cfg["source"]``（mairui/baostock）；未给时沿用 LEGACY_SOURCE
    （BaoStock）以兼容既有调用，命令行入口会先补上缺省源（mairui）。

    麦蕊并发模型（2026-12 起，适配钻石版 6000 次/分钟）：
    - 一个任务 = 一个 ``(code, kl_type, autype)``；默认 64 个在途任务；
    - HTTP 层由 ``MairuiClient`` 的线程安全均匀限速器控制（默认 90 QPS）；
    - 任务之间不再逐个 ``request_interval_seconds`` sleep；该字段仅对
      BaoStock 生效（免费源仍需串行限频）；
    - ``workers``/``max_qps`` 可来自配置或命令行；BaoStock 强制串行；
    - DuckDB 写由 ``KLineStore`` 的进程内锁串行化，网络拉取仍是并发的。

    失败处理（针对 2026-09-21 被掐断连接后 11 秒秒失败 2 万条的事故）：
    - 任务失败同样指数退避，禁止零等待连打；
    - 连续失败 SESSION_RESET_AFTER 个任务 → 重连数据源；
    - 连续失败达到 max_consecutive_failures → 抛 BatchAborted 中止批量
      （入库幂等，重跑同一条命令即从断点续传）。
    """
    src = resolve_source(cfg.get("source"), default=LEGACY_SOURCE)
    api_cls = _source_api_class(src)

    db_path = cfg.get("db_path", DEFAULT_DB_PATH)
    cal = get_calendar()
    # 麦蕊的节奏由客户端限速器统一控制；旧配置里的 request_interval_seconds
    # 只保留给 BaoStock（0.5s ≈ 2 QPS 的免费源限频）。
    sleep = (
        0.0
        if normalize_source(src) == "mairui"
        else cfg.get("request_interval_seconds", DEFAULT_REQUEST_INTERVAL)
    )
    retries = cfg.get("retry_attempts", DEFAULT_RETRY_ATTEMPTS)
    abort_after = cfg.get("max_consecutive_failures", ABORT_AFTER)
    skip_fresh = cfg.get("skip_fresh", True)
    bar_lag_minutes = cfg.get("bar_lag_minutes", DEFAULT_BAR_LAG_MINUTES)
    workers = _resolve_mairui_workers(cfg, src)
    max_qps = cfg.get("max_qps")
    results: dict = {}
    state = _IngestBatchState(results, abort_after, src)
    init_source(src, max_qps=max_qps)
    try:
        jobs = iter_ingest_jobs(cfg, source=src)
        if workers <= 1:
            for job in jobs:
                _process_job(
                    job, state=state, cfg=cfg, src=src, db_path=db_path, cal=cal,
                    sleep=sleep, retries=retries, skip_fresh=skip_fresh,
                    bar_lag_minutes=bar_lag_minutes,
                )
                if state.abort.is_set():
                    break
        else:
            job_list = list(jobs)
            if job_list:
                log.info(
                    "麦蕊并发批量灌数：%d 个任务，workers=%d，max_qps=%s",
                    len(job_list), min(workers, len(job_list)),
                    max_qps if max_qps is not None else "默认/环境变量",
                )
            with ThreadPoolExecutor(
                max_workers=max(1, min(workers, len(job_list) or 1)),
                thread_name_prefix="mairui-ingest",
            ) as pool:
                list(pool.map(
                    lambda job: _process_job(
                        job, state=state, cfg=cfg, src=src, db_path=db_path,
                        cal=cal, sleep=sleep, retries=retries,
                        skip_fresh=skip_fresh, bar_lag_minutes=bar_lag_minutes,
                    ),
                    job_list,
                ))
        if state.abort.is_set():
            raise BatchAborted(
                "连续失败 %d 次（阈值 %d），中止批量；"
                "已入库数据有效，重跑同一条命令可从断点续传"
                % (state.fail_streak, abort_after),
                results,
            )
    finally:
        try:
            api_cls.do_close()
        except Exception as e:
            log.debug("登出/释放数据源失败（忽略）: %s", e)
    return results


def report_status(store: KLineStore, cfg: dict) -> list:
    """返回每条目的数据水位（最新 time_key），用于状态可查。"""
    rows = []
    for code, kt, au in iter_ingest_jobs(cfg):
        wm = store.max_time_key(code, kt.name, au.name)
        rows.append((code, kt.name, au.name, wm))
    return rows


def check_staleness(store: KLineStore, cfg: dict, now=None, thresholds=None) -> list:
    """停更告警：水位在阈值时长内未推进（或无数据）则告警。

    阈值按级别粒度区分：分钟级默认 0.5h，日线及以上默认 48h（覆盖周末/长假），
    可用 thresholds 覆盖，形如 {"intraday": 0.5, "day": 48.0}。
    """
    now = now or datetime.now()
    thresholds = thresholds or DEFAULT_STALE_HOURS
    alerts = []
    for code, kt, au in iter_ingest_jobs(cfg):
        wm = store.max_time_key(code, kt.name, au.name)
        if wm is None:
            alerts.append({"code": code, "kl_type": kt.name, "autype": au.name,
                           "latest": None, "reason": "no-data"})
            continue
        age_h = (now - datetime.strptime(wm, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
        limit = thresholds["intraday"] if kt.value < KL_TYPE.K_DAY.value else thresholds["day"]
        if age_h > limit:
            alerts.append({"code": code, "kl_type": kt.name, "autype": au.name,
                           "latest": wm, "age_hours": round(age_h, 2), "reason": "stale"})
    return alerts


def _single_stock_cfg(args) -> dict:
    """--status/--check-stale 的单股配置（未显式给 autype 时按级别取）。"""
    k_type = parse_kl_type(args.kl_type)
    autype = parse_autype(args.autype) if args.autype else autype_for(k_type)
    return {"stocks": [{"code": args.code, "kl_types": [k_type.name],
                        "autypes": [autype.name]}]}


def main(argv=None):
    p = argparse.ArgumentParser(description="拉取原始 K 线并幂等写入 DuckDB")
    p.add_argument("--code", help="股票代码，如 sz.000001（配置文件模式可省略）")
    p.add_argument("--kl-type", help="K 线级别，如 K_DAY/K_60M/K_5M")
    p.add_argument("--source", choices=SUPPORTED_SOURCES, default=None,
                   help="数据源：mairui（默认，主源）/ baostock（备份源）；"
                        "配置文件可用 source 字段指定，--source 优先")
    p.add_argument("--autype", default=None,
                   help="复权类型 QFQ/HFQ/NONE；缺省按级别取（分钟级 NONE、"
                        "日线及以上 QFQ，见 CEnum.autype_for）")
    p.add_argument("--begin", help="起始日期 YYYY-MM-DD；与 --end 一起进入区间重刷"
                                   "（该区间删除后重写，其余历史不变；缺省取库内最早一行）")
    p.add_argument("--end", help="结束日期 YYYY-MM-DD（默认今天）；单独指定即重刷"
                                 "「库内最早一行 ~ 该日期」")
    p.add_argument("--full", action="store_true", help="全量重刷（清空后重拉）")
    p.add_argument("--chunk-days", type=int, default=None, help="首次回填分块大小（天）")
    p.add_argument("--check-gaps", action="store_true", help="灌数后检测缺失交易日")
    p.add_argument("--db-path", default=DEFAULT_DB_PATH, help="DuckDB 库路径")
    p.add_argument("--config", help="JSON 配置文件路径，驱动批量灌数")
    p.add_argument("--code-prefix", help="批量模式按代码前缀过滤（如 sz. 只跑深市）")
    p.add_argument("--status", action="store_true", help="打印每股票数据水位后退出")
    p.add_argument("--check-stale", action="store_true", help="检查停更并告警后退出")
    p.add_argument("--sleep", type=float, default=None,
                   help="接口请求间隔秒数（仅 BaoStock 生效，默认 %.1f）；"
                        "麦蕊由 --max-qps 统一限速" % DEFAULT_REQUEST_INTERVAL)
    p.add_argument("--workers", type=int, default=None,
                   help="麦蕊批量灌数并发任务数（默认 %d；baostock 强制串行；"
                        "也可用环境变量 %s）" % (DEFAULT_MAIRUI_WORKERS, MAIRUI_WORKERS_ENV))
    p.add_argument("--max-qps", type=float, default=None,
                   help="麦蕊请求速率上限（次/秒；默认 90 = 5400/分钟，"
                        "低于钻石版 6000/分钟；0=不限；也可用 MAIRUI_MAX_QPS）")
    p.add_argument("--retries", type=int, default=None,
                   help="单次拉取失败的重试次数（指数退避+重登会话，默认 %d）" % DEFAULT_RETRY_ATTEMPTS)
    p.add_argument("--abort-after", type=int, default=None,
                   help="连续失败任务数达到该值则中止批量（默认 %d）" % ABORT_AFTER)
    p.add_argument("--force", action="store_true",
                   help="忽略「已是最新」判定，总是请求接口（默认已是最新则跳过）")
    p.add_argument("--bar-lag-minutes", type=int, default=None,
                   help="判定「本应存在的最新 K 线」时对当前时间回拨的分钟数"
                        "（数据源发布延迟，默认 %d；调大更保守、最新一根 bar 晚一轮入库）"
                        % DEFAULT_BAR_LAG_MINUTES)
    p.add_argument("--verbose", action="store_true", help="打印 DEBUG 日志")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # --status / --check-stale 优先于批量灌数：二者只读，不应触发拉取
    if args.status:
        if not args.config and (not args.code or not args.kl_type):
            p.error("--status 需 --config 或 --code + --kl-type")
        cfg = load_config(args.config) if args.config else _single_stock_cfg(args)
        cfg["source"] = resolve_source(args.source, cfg.get("source"),
                                       default=DEFAULT_SOURCE)
        if args.code_prefix:
            cfg["code_prefix"] = args.code_prefix
        with KLineStore(args.db_path, read_only=True) as store:
            for code, kt_name, au_name, wm in report_status(store, cfg):
                print(f"{code}\t{kt_name}\t{au_name}\t{wm}")
        return 0

    if args.check_stale:
        if not args.config and (not args.code or not args.kl_type):
            p.error("--check-stale 需 --config 或 --code + --kl-type")
        cfg = load_config(args.config) if args.config else _single_stock_cfg(args)
        cfg["source"] = resolve_source(args.source, cfg.get("source"),
                                       default=DEFAULT_SOURCE)
        if args.code_prefix:
            cfg["code_prefix"] = args.code_prefix
        with KLineStore(args.db_path, read_only=True) as store:
            alerts = check_staleness(store, cfg)
        for a in alerts:
            print(f"[STALE] {a}")
        print(f"stale alerts: {len(alerts)}")
        return 1 if alerts else 0

    if args.config:
        cfg = load_config(args.config)
        cfg["source"] = resolve_source(args.source, cfg.get("source"),
                                       default=DEFAULT_SOURCE)
        if args.code_prefix:
            cfg["code_prefix"] = args.code_prefix
        if args.sleep is not None:
            cfg["request_interval_seconds"] = args.sleep
        if args.workers is not None:
            cfg["workers"] = args.workers
        if args.max_qps is not None:
            cfg["max_qps"] = args.max_qps
        if args.retries is not None:
            cfg["retry_attempts"] = args.retries
        if args.abort_after is not None:
            cfg["max_consecutive_failures"] = args.abort_after
        if args.bar_lag_minutes is not None:
            cfg["bar_lag_minutes"] = args.bar_lag_minutes
        if args.force:
            cfg["skip_fresh"] = False
        if args.full:
            cfg["full"] = True
        aborted = None
        try:
            results = ingest_from_config(cfg)
        except BatchAborted as e:
            results = e.results
            aborted = str(e)
            log.error("批量中止：%s", e)
        ok = sum(1 for r in results.values() if r["status"] == "ok")
        skipped = sum(1 for r in results.values() if r["status"] == "skipped")
        failed = sum(1 for r in results.values() if r["status"] == "failed")
        print(f"batch ingest done: {ok} ok, {skipped} skipped（已是最新，未请求接口）, "
              f"{failed} failed" + (f"（已中止：{aborted}）" if aborted else ""))
        return 0 if failed == 0 and aborted is None else 1

    if not args.code or not args.kl_type:
        p.error("单股模式需 --code 与 --kl-type（或改用 --config）")

    source = resolve_source(args.source, default=DEFAULT_SOURCE)
    k_type = parse_kl_type(args.kl_type)
    autype = parse_autype(args.autype) if args.autype else autype_for(k_type)
    cal = get_calendar()
    if args.max_qps is not None and normalize_source(source) == "mairui":
        # 先把限速写入共享客户端；ingest() 内部的 init_source(retries=0) 会保留它。
        init_source(source, max_qps=args.max_qps)

    # 指数分钟线：BaoStock 没有（必抛「指数是没有分钟级别数据的」），麦蕊支持（实测）。
    # 这里对不支持的数据源前置判定并正常退出 0：批量脚本（Script/sync_kl.bat）按退出码
    # 统计失败级别数，这种「请求必然失败」的任务不该被算作失败、也不该让断点续跑每次重试。
    if (k_type.value < KL_TYPE.K_DAY.value and is_index_code(args.code)
            and not source_supports_index_intraday(source)):
        print(f"skip: {args.code} 是指数，{source} 无 {k_type.name} 级别数据（不请求接口）")
        return 0

    stats = {}
    with KLineStore(args.db_path) as store:
        n = ingest(
            args.code, k_type, autype, store,
            begin=args.begin, end=args.end, full=args.full,
            chunk_days=args.chunk_days, cal=cal, check_gaps=args.check_gaps,
            sleep=(
                args.sleep
                if args.sleep is not None
                else (0.0 if normalize_source(source) == "mairui"
                      else DEFAULT_REQUEST_INTERVAL)
            ),
            retries=args.retries if args.retries is not None else DEFAULT_RETRY_ATTEMPTS,
            skip_fresh=not args.force,
            bar_lag_minutes=(args.bar_lag_minutes if args.bar_lag_minutes is not None
                             else DEFAULT_BAR_LAG_MINUTES),
            stats=stats,
            source=source,
        )
    if stats.get("skipped"):
        print(f"skip: {args.code} {k_type.name} {autype.name} 已是最新"
              f"（水位 {stats['watermark']} ≥ 应有 {stats['expected']}），未请求接口")
    else:
        print(f"done: wrote {n} rows for {args.code} {k_type.name} {autype.name}")
    # 无论本轮是否真写入，都确保该标的在 PG stock 表里存在（K 线页搜索依赖）
    sync_pg_stock_master(args.code, k_type.name, autype.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
