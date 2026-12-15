# -*- coding: utf-8 -*-
"""
盘中分钟级接入引擎：短周期轮询拉取已收盘 bar → 幂等落库 → 水位通知重算。

对应 openspec 变更 persist-kl-to-duckdb 的 D7 / D12 / D14：
- 轮询间隔默认 1 分钟，仅在交易时段运行（收盘后补拉收尾由外部 cron 负责）。
- 只持久化并计算「已收盘」bar（time_key ≤ now）；形成中的 bar 不进计算。
- 新 bar 落库 → DuckDB 表内水位 max(time_key) 前进 → 推进 last_processed_time 游标
  （存 PG，见 DataAPI/RecomputeCursor.py）→ 触发重算。
- 限频（poll_interval 间隔）、指数退避、单股票失败隔离。

用法（需 --pg-dsn 以排除 ST 股票，缺省/不可达即失败关闭）：
    python Data/intraday_poll.py --config ingest_config.json --pg-dsn "host=... dbname=..."
    python Data/intraday_poll.py --config ingest_config.json --pg-dsn "host=... dbname=..." --once  # 单轮（测试/手动补拉）
    python Data/intraday_poll.py --config ingest_config.json --pg-dsn "..." --source akshare  # 切回东财分钟线

分钟数据源 ``--source`` 默认 ``mairui``：走麦蕊「当日分钟K线增量」，一次拿到
该股当日全部分钟 bar；``akshare`` 保持原有 ``MinuteAPI.CMinute`` 路径。
"""

import argparse
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import pandas as pd

from ChanAnalyse.Common.CEnum import DATA_FIELD, KL_TYPE
from ChanAnalyse.DataAPI.IngestUtil import iter_ingest_jobs, klu_to_row, load_config, validate
from ChanAnalyse.DataAPI.KLineStore import KLineStore, DEFAULT_DB_PATH, ctime_to_str
from ChanAnalyse.DataAPI.RecomputeCursor import MemoryCursor, RecomputeCursor

log = logging.getLogger("intraday_poll")

BACKOFF_BASE = 2.0  # 指数退避基数（秒），封顶 64 * BASE

#: 麦蕊盘中轮询的默认并发。MairuiClient 另行统一限速（默认 90 QPS）；
#: akshare 备份源保持串行（requests/akshare 调用不保证线程安全）。
DEFAULT_MAIRUI_WORKERS = 64
MAX_MAIRUI_WORKERS = 256
MAIRUI_WORKERS_ENV = "MAIRUI_WORKERS"


# ---------------------------------------------------------------------------
# 交易时段与已收盘判定
# ---------------------------------------------------------------------------
def is_in_session(now: datetime, sessions) -> bool:
    """now 是否落在任一交易时段内；sessions 形如 [["09:30","11:30"],["13:00","15:00"]]。"""
    hm = now.strftime("%H:%M")
    return any(s <= hm <= e for s, e in sessions)


def filter_closed_bars(df: pd.DataFrame, now: str) -> pd.DataFrame:
    """只保留已收盘 bar：time_key（即 bar 收盘时刻）<= now。"""
    if df is None or df.empty:
        return df
    return df[df["time_key"] <= now]


# ---------------------------------------------------------------------------
# 分钟数据源：麦蕊「当日分钟K线增量」
# ---------------------------------------------------------------------------
class CMairuiToday:
    """麦蕊「当日分钟K线增量」来源（``/hsstock/today/{code}/{period}/{licence}``）。

    与 ``MairuiAPI.CMairui``（历史 K 线，``/hsstock/history``）互补：本来源每次
    请求返回该股**当日全部**分钟 bar，盘中轮询不必按 ``begin`` 分段回补，请求数
    比逐 bar 轮询省一个量级。

    - 请求仍是「一次拿全当日」，但会丢弃 ``time_key <= begin_date``（库内水位）的行，
      只 yield 新 bar，避免每分钟把当日全部 bar 重复 upsert（写放大）；已收盘分钟
      bar 视为最终值，放弃「同日修订自愈」。
    - 本来源**不负责跨日回补**：漏掉的交易日由外部 cron 调 ``CMairui`` 历史端点补齐。
    - 空数组（盘前/非交易日/无成交）是正常返回：yield 空、不报错，``run_once``
      因此不推进游标、不触发退避。
    - 网络/接口错误失败开放（yield 空）；证书缺失属配置错误，由 :meth:`do_init`
      在启动期抛出（与 ``CMairui`` 一致）。证书只从环境变量 ``MAIRUI_LICENCE`` 读取。
    """

    #: 麦蕊支持指数分钟（实测），盘中轮询保留指数分钟任务；akshare 东财不支持。
    supports_index_intraday = True

    def __init__(self, code, k_type=KL_TYPE.K_5M, begin_date=None,
                 end_date=None, autype=None):
        self.code = code
        self.k_type = k_type
        self.begin_date = begin_date
        self.end_date = end_date
        self.autype = autype

    def get_kl_data(self):
        # 延迟导入：--source akshare 时无需加载麦蕊/HTTP 依赖。
        # 行解析与停牌判定复用 MairuiAPI 的内部实现，避免两套 OHLC/停牌语义漂移。
        from ChanAnalyse.DataAPI.MairuiAPI import (
            CMairui,
            _PERIOD_MAP,
            _create_item_dict,
            _is_suspended_row,
            to_mairui_code,
        )
        from ChanAnalyse.DataAPI.mairui_client import MairuiError
        from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit

        if self.k_type.value >= KL_TYPE.K_DAY.value:
            raise ValueError(f"CMairuiToday 仅支持分钟级别，不支持 {self.k_type}")
        period = _PERIOD_MAP.get(self.k_type)
        if period is None:
            raise ValueError(f"MairuiAPI 不支持该级别：{self.k_type}")

        # 与 CMairui 共用证书与限速客户端：并发请求共享线程安全限速器。
        mcode = to_mairui_code(self.code)
        licence = CMairui._licence()
        client = CMairui._client_for()
        path = f"/hsstock/today/{mcode}/{period}/{licence}"
        try:
            rows = client.get(path)
        except MairuiError as exc:
            log.warning("麦蕊当日增量取数失败开放：code=%s retryable=%s",
                        self.code, exc.retryable)
            return

        if not isinstance(rows, list):
            log.warning("麦蕊当日增量返回不是数组，失败开放：type=%s", type(rows).__name__)
            return

        items = []
        for row in rows:
            if _is_suspended_row(row):
                log.debug("麦蕊当日增量停牌 bar 丢弃：code=%s time=%s", self.code, row.get("t"))
                continue
            item = _create_item_dict(row, self.code, k_type=self.k_type)
            if item is not None:
                items.append(item)
        # CChan/validate 都要求时间单调，显式排序（与 CMairui 一致）。
        items.sort(key=lambda item: (
            item[DATA_FIELD.FIELD_TIME].year,
            item[DATA_FIELD.FIELD_TIME].month,
            item[DATA_FIELD.FIELD_TIME].day,
            item[DATA_FIELD.FIELD_TIME].hour,
            item[DATA_FIELD.FIELD_TIME].minute,
            item[DATA_FIELD.FIELD_TIME].second,
        ))
        # 同端点一次拿全当日，但只 yield 晚于库内水位（begin_date）的行：
        # 省掉每分钟对当日已落库 bar 的重复 upsert，跨日回补交给外部 cron。
        begin = str(self.begin_date) if self.begin_date else ""
        if begin:
            items = [it for it in items
                     if ctime_to_str(it[DATA_FIELD.FIELD_TIME]) > begin]
        for item in items:
            yield CKLine_Unit(item)

    # ------------------------------------------------------------------ 生命周期
    @classmethod
    def do_init(cls, max_qps=None):
        """启动期校验证书并建立共享客户端（委托 ``CMairui``；缺证书抛 ``RuntimeError``）。"""
        from ChanAnalyse.DataAPI.MairuiAPI import CMairui

        CMairui.do_init(max_qps=max_qps)

    @classmethod
    def do_close(cls):
        """释放与 ``CMairui`` 共享的客户端。"""
        from ChanAnalyse.DataAPI.MairuiAPI import CMairui

        CMairui.do_close()


# ---------------------------------------------------------------------------
# 拉取与落库
# ---------------------------------------------------------------------------
def poll_once(minute_cls, code, k_type, autype, store: KLineStore, now: str, begin=None,
              source=None):
    """拉取一次分钟线、过滤未收盘 bar、校验、upsert，返回新水位（无新数据返回 None）。

    ``source`` 写入 kline.source（mairui/akshare），与日线灌数保持同一口径。
    """
    if begin is None:
        wm = store.max_time_key(code, k_type.name, autype.name)
        begin = wm or "2000-01-01 09:30:00"

    api = minute_cls(code=code, k_type=k_type, begin_date=begin, end_date=now, autype=autype)
    klus = list(api.get_kl_data())
    if not klus:
        return None

    df = pd.DataFrame([klu_to_row(k, code, k_type, autype, source=source) for k in klus])
    closed = filter_closed_bars(df, now)
    if closed.empty:
        return None

    valid, rejected, warns = validate(closed)
    for w in warns:
        log.warning("[%s] %s", code, w)
    if rejected:
        log.warning("[%s] 拒绝 %d 行非法数据", code, rejected)
    if not valid.empty:
        store.upsert(valid)
    return store.max_time_key(code, k_type.name, autype.name)


# ---------------------------------------------------------------------------
# 单轮：遍历所有股票，退避 + 失败隔离 + 重算通知
# ---------------------------------------------------------------------------
def _include_index_intraday(minute_cls):
    """指数分钟任务是否保留：麦蕊支持（类属性），其余源（akshare 东财）剔除。

    ``minute_cls`` 为 ``None``（未指定分钟源）时返回 ``None``，交由
    ``iter_ingest_jobs`` 按配置 source / LEGACY_SOURCE 判定，保持既有行为。
    """
    if minute_cls is None:
        return None
    return bool(getattr(minute_cls, "supports_index_intraday", False))


def iter_intraday_jobs(cfg: dict, minute_cls=None):
    """仅遍历分钟级 (code, kl_type, autype) 条目（盘中不处理日线及以上）。

    指数分钟按分钟源能力保留/剔除：麦蕊支持（``supports_index_intraday=True``），
    akshare 东财不支持（保持剔除）。``minute_cls=None`` 时沿用 ``iter_ingest_jobs``
    对配置 source 的默认判定。
    """
    include_index_intraday = _include_index_intraday(minute_cls)
    for code, kt, au in iter_ingest_jobs(
        cfg, include_index_intraday=include_index_intraday
    ):
        if kt.value < KL_TYPE.K_DAY.value:
            yield code, kt, au


# ---------------------------------------------------------------------------
# ST 股票排除（exclude-st-stocks）：名称来源为 PG stock 表，失败关闭
# ---------------------------------------------------------------------------
# 语义与 WebAPI/stock_store.is_st_name 一致（来源：WebAPI/stock_store.py L63-L71）。
# 本脚本直接以 psycopg2 裸 SQL 连 PG（沿用 RecomputeCursor 的连接风格），
# 不依赖 WebAPI/stock_store.py 的 `_get_pg_conn` 连接方式，保持文件内一致性。
_ST_NAME_RE = re.compile(r"^\*?ST", re.IGNORECASE)


def _is_st_name(name) -> bool:
    """名称前缀判定 ST/*ST（大小写不敏感，忽略首尾空白）；None/空串不算 ST。"""
    return _ST_NAME_RE.match((name or "").strip()) is not None


def exclude_st_codes_from_cfg(cfg: dict, pg_dsn: str) -> list[str]:
    """剔除配置中的 ST 股票并打印剔除清单（就地修改 cfg["stocks"]）。

    名称来源为 PG stock 表；未提供 --pg-dsn 或 PG 不可达时抛 RuntimeError（失败关闭，
    不输出未经过滤的集合）。返回被剔除的代码列表（升序）。
    """
    stocks = cfg.get("stocks", [])
    if not stocks:
        return []

    codes = list(dict.fromkeys(s["code"] for s in stocks))  # 去重保序

    if not pg_dsn:
        raise RuntimeError("未提供 --pg-dsn，无法查询股票名称以排除 ST（失败关闭）")

    import psycopg2

    try:
        conn = psycopg2.connect(pg_dsn)
    except Exception as e:
        raise RuntimeError(f"PG 不可达，无法查询股票名称以排除 ST：{e}")

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT code, name FROM stock WHERE code = ANY(%s)", (codes,))
            names = {r[0]: r[1] for r in cur.fetchall()}
    finally:
        conn.close()

    st_codes = sorted(c for c in codes if _is_st_name(names.get(c)))
    if st_codes:
        st_set = set(st_codes)
        cfg["stocks"] = [s for s in stocks if s["code"] not in st_set]
        print(f"剔除 ST 股票 {len(st_codes)} 只：{', '.join(st_codes)}")
    return st_codes


def _resolve_workers(cfg, source, workers=None) -> int:
    """解析盘中轮询并发数；只有麦蕊路径允许并发，akshare 固定串行。"""
    if source != "mairui":
        return 1
    if workers is None:
        workers = cfg.get("workers")
    if workers is None:
        workers = os.environ.get(MAIRUI_WORKERS_ENV, DEFAULT_MAIRUI_WORKERS)
    try:
        workers = int(workers)
    except (TypeError, ValueError):
        log.warning("workers 不是整数（%r），回退默认 %d", workers, DEFAULT_MAIRUI_WORKERS)
        return DEFAULT_MAIRUI_WORKERS
    if workers > MAX_MAIRUI_WORKERS:
        log.warning("workers=%d 超过上限 %d，按上限执行", workers, MAX_MAIRUI_WORKERS)
        workers = MAX_MAIRUI_WORKERS
    return max(1, workers)


def run_once(cfg, store, minute_cls, cursor, recompute_fn, now, backoff=None, begin=None,
             source=None, workers=None):
    """一轮拉取：对每只股票拉取已收盘 bar、落库、推进重算游标。

    单股失败不影响其余（隔离），并按指数退避延后重试。
    麦蕊路径用线程池并发发起 HTTP 拉取（默认 64 个任务；请求速率由
    ``MairuiClient`` 的全局限速器控制），落库/游标/重算仍在主线程串行执行，
    避免 CChan 重算与游标共享状态出现并发问题。
    返回更新后的 backoff 状态字典。
    """
    backoff = backoff if backoff is not None else {}
    workers = _resolve_workers(cfg, source, workers)
    if workers > 1:
        ready = []
        for job in iter_intraday_jobs(cfg, minute_cls):
            code, kt, au = job
            key = (code, kt.name, au.name)
            bf = backoff.get(key)
            if bf and time.time() < bf["next_retry"]:
                continue  # 仍在退避窗口内，本轮跳过
            ready.append(job)
        if not ready:
            return backoff

        def _fetch(job):
            code, kt, au = job
            try:
                return job, poll_once(
                    minute_cls, code, kt, au, store, now, begin=begin, source=source
                ), None
            except Exception as exc:  # noqa: BLE001 - 单股失败隔离
                return job, None, exc

        with ThreadPoolExecutor(
            max_workers=min(workers, len(ready)), thread_name_prefix="mairui-poll"
        ) as pool:
            futures = [pool.submit(_fetch, job) for job in ready]
            for future in as_completed(futures):
                job, wm, exc = future.result()
                code, kt, au = job
                key = (code, kt.name, au.name)
                if exc is not None:
                    log.error("[%s/%s/%s] 盘中拉取失败：%s", code, kt.name, au.name, exc)
                    bf = backoff.get(key, {"failures": 0, "next_retry": 0.0})
                    bf["failures"] += 1
                    bf["next_retry"] = (
                        time.time() + BACKOFF_BASE * (2 ** min(bf["failures"] - 1, 6))
                    )
                    backoff[key] = bf
                    continue
                backoff.pop(key, None)  # 成功即重置
                if wm is not None:
                    last = cursor.get(code, kt.name, au.name)
                    if last is None or wm > last:
                        if recompute_fn is not None:
                            recompute_fn(code, kt, au)
                        cursor.set(code, kt.name, au.name, wm)
        return backoff

    for code, kt, au in iter_intraday_jobs(cfg, minute_cls):
        key = (code, kt.name, au.name)
        bf = backoff.get(key)
        if bf and time.time() < bf["next_retry"]:
            continue  # 仍在退避窗口内，本轮跳过

        try:
            wm = poll_once(minute_cls, code, kt, au, store, now, begin=begin, source=source)
            if wm is not None:
                last = cursor.get(code, kt.name, au.name)
                if last is None or wm > last:
                    if recompute_fn is not None:
                        recompute_fn(code, kt, au)
                    cursor.set(code, kt.name, au.name, wm)
            backoff.pop(key, None)  # 成功即重置
        except Exception as e:
            log.error("[%s/%s/%s] 盘中拉取失败：%s", code, kt.name, au.name, e)
            bf = backoff.get(key, {"failures": 0, "next_retry": 0.0})
            bf["failures"] += 1
            bf["next_retry"] = time.time() + BACKOFF_BASE * (2 ** min(bf["failures"] - 1, 6))
            backoff[key] = bf
    return backoff


# ---------------------------------------------------------------------------
# 重算
# ---------------------------------------------------------------------------
def make_recompute(db_path):
    """构造默认重算函数：以 DuckDB 源离线跑 CChan，产出最新笔/段/买卖点。"""

    def recompute(code, k_type, autype):
        from ChanAnalyse.DataAPI.DuckDBAPI import CDuckDB
        from ChanAnalyse.Chan import CChan

        CDuckDB.db_path = db_path
        chan = CChan(code=code, data_src="custom:DuckDBAPI.CDuckDB",
                     lv_list=[k_type], autype=autype)
        kl = chan[k_type]
        log.info("[%s/%s] 重算完成：笔 %d 段 %d 买卖点 %d",
                 code, k_type.name, len(kl.bi_list), len(kl.seg_list), len(kl.bs_point_lst))

    return recompute


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------
def resolve_minute_source(source: str):
    """按 ``--source`` 选择分钟数据源类（构造签名与 ``poll_once`` 的调用一致）。"""
    if source == "mairui":
        return CMairuiToday
    if source == "akshare":
        from ChanAnalyse.DataAPI.MinuteAPI import CMinute

        return CMinute
    raise ValueError(f"未知分钟数据源：{source!r}")


def run_loop(cfg, store, minute_cls, cursor, recompute_fn=None, *, source=None,
             poll_interval=None, sessions=None, max_iterations=None, sleep_fn=time.sleep,
             workers=None):
    """盘中轮询主循环：交易时段内反复 run_once，间隔 poll_interval 秒。"""
    poll_interval = poll_interval or cfg.get("poll_interval_seconds", 60)
    sessions = sessions or cfg.get("trading_sessions", [["09:30", "11:30"], ["13:00", "15:00"]])
    backoff = {}
    i = 0
    while True:
        now_dt = datetime.now()
        now = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        if is_in_session(now_dt, sessions):
            backoff = run_once(cfg, store, minute_cls, cursor, recompute_fn, now,
                               backoff=backoff, source=source, workers=workers)
        else:
            log.debug("非交易时段，跳过本轮")
        i += 1
        if max_iterations is not None and i >= max_iterations:
            break
        sleep_fn(poll_interval)


def build_arg_parser():
    p = argparse.ArgumentParser(description="盘中分钟级接入 + 水位通知重算")
    p.add_argument("--config", required=True, help="JSON 配置文件路径")
    p.add_argument("--db-path", default=DEFAULT_DB_PATH, help="DuckDB 库路径")
    p.add_argument("--pg-dsn", default=None, help="PostgreSQL 连接串；用于排除 ST 股票（必需），缺省/不可达则失败关闭")
    p.add_argument("--source", choices=("mairui", "akshare"), default="mairui",
                   help="分钟数据源：mairui=麦蕊当日分钟增量（默认，一次拿全当日 bar），akshare=东财分钟线")
    p.add_argument("--workers", type=int, default=None,
                   help="麦蕊分钟拉取并发任务数（默认 %d；akshare 强制串行；"
                        "也可用环境变量 %s）" % (DEFAULT_MAIRUI_WORKERS, MAIRUI_WORKERS_ENV))
    p.add_argument("--max-qps", type=float, default=None,
                   help="麦蕊请求速率上限（次/秒；默认 90 = 5400/分钟；0=不限；"
                        "也可用 MAIRUI_MAX_QPS）")
    p.add_argument("--once", action="store_true", help="只跑一轮后退出（而非常驻循环）")
    p.add_argument("--no-recompute", action="store_true", help="仅落库不触发重算")
    p.add_argument("--verbose", action="store_true", help="打印 DEBUG 日志")
    return p


def main(argv=None):
    args = build_arg_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    cfg = load_config(args.config)
    db_path = cfg.get("db_path", args.db_path)

    # ST 股票排除（失败关闭：无名称来源即非零退出，不输出未经过滤的集合）
    try:
        exclude_st_codes_from_cfg(cfg, args.pg_dsn)
    except RuntimeError as e:
        log.error("ST 排除失败：%s", e)
        return 1

    # 分钟数据源：默认麦蕊「当日分钟增量」，akshare 为原东财路径（延迟导入）
    minute_cls = resolve_minute_source(args.source)
    # 启动期校验（失败关闭）：缺证书/配置错误直接非零退出，避免每只股票每轮
    # 打一条 ERROR、无限退避、零落库而 --once 仍返回 0。akshare 的 do_init 为空操作。
    try:
        if args.source == "mairui" and args.max_qps is not None:
            minute_cls.do_init(max_qps=args.max_qps)
        else:
            minute_cls.do_init()
    except RuntimeError as e:
        log.error("分钟数据源初始化失败：%s", e)
        return 1

    cursor = RecomputeCursor(args.pg_dsn) if args.pg_dsn else MemoryCursor()
    recompute_fn = None if args.no_recompute else make_recompute(db_path)

    with KLineStore(db_path) as store:
        if args.once:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            run_once(cfg, store, minute_cls, cursor, recompute_fn, now,
                     source=args.source, workers=args.workers)
        else:
            run_loop(cfg, store, minute_cls, cursor, recompute_fn,
                     source=args.source,
                     poll_interval=cfg.get("poll_interval_seconds", 60),
                     workers=args.workers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
