# -*- coding: utf-8 -*-
"""
板块缠论独立入口（Phase 7 Task 7.6）——**不复用** `chan_service`。

为什么必须独立：
    1. `chan_service._compute_chan` 硬编码 `autype=autype_for(kl_type)`（日线
       及以上 → `AUTYPE.QFQ`）；板块指数没有复权概念，DuckDB 里只存
       `autype='NONE'`，走它必然读不到数据（或读到个股口径）。
    2. `chan_service` 的代码路径会经过 `markets.normalize_code` 等归一化，
       把 `bk.BK0995` 改写成 `US.BK0995` 或判成 `us` 市场。
    3. 板块买卖点不能落 `bsp_index`（会污染 Phase 5 的个股守门统计），落
       独立的 `sector_structure` 表（见 `sector_structure_store`）。

本模块只做三件事：
    - 构造 `CChan(code="bk.BK0995", data_src="custom:DuckDBAPI.CDuckDB",
      autype=AUTYPE.NONE, ...)`；
    - 把笔/段/中枢/买卖点摘要成契约行；
    -（可选）调用 store 落 PG。

失败开放：板块无 K 线时返回 ``None``。注意内核在**最高级别无数据**时实际抛
的是 `IndexError`（`CKLine_List.cal_seg_and_zs` 对空 `lst` 取 `[-1]`），
`CChan.load` 末尾的 `CChanException("最高级别没有获得任何数据")` 反而走不到，
因此两种异常都要捕获。
"""

import logging
from datetime import date as _date
from datetime import datetime
from typing import Any, Optional

from ChanAnalyse.Bi.Bi import BI_DIR
from ChanAnalyse.Chan import CChan
from ChanAnalyse.ChanConfig import CChanConfig
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE
from ChanAnalyse.Common.ChanException import CChanException
from ChanAnalyse.DataAPI.DuckDBAPI import CDuckDB
from ChanAnalyse.DataAPI.sector_code import split_sector_code
from ChanAnalyse.DataAPI.KLineStore import ctime_to_str

from .sector_structure_store import upsert_sector_structure

log = logging.getLogger("sector_chan_service")

# 中央 K 线库中板块的 code 前缀（Phase 7 Task 7.3/7.4 落库口径）。
KLINE_CODE_PREFIX = "bk."

# 板块 K 线一律走本地 DuckDB（东财采集已落库，计算不触网）。
DATA_SRC = "custom:DuckDBAPI.CDuckDB"

# structure_json 里保留的最近元素数量：供 LLM/证据链阅读，不做全量几何
# （全量落库是 chan_structure 的职责，板块只需要「最近结构长什么样」）。
_RECENT_BI = 5
_RECENT_SEG = 3
_RECENT_ZS = 3
_RECENT_BSP = 5


def _split_sector_code(sector_code) -> tuple[str, str]:
    """板块码 → (DuckDB kline.code, 裸板块码)，唯一实现在 ``DataAPI.sector_code``。

    这里不再自己拼前缀：曾因本函数不做 ``upper()``，``bk.bk0995`` 与
    ``sector_daily.sector_code='BK0995'`` 变成两个码空间（第二轮 review M3）。
    """
    return split_sector_code(sector_code)


def _resolve_kl_type(kl_type) -> KL_TYPE:
    """str/枚举 → KL_TYPE；未知级别抛 ValueError（配置错误，不静默降级）。"""
    if isinstance(kl_type, KL_TYPE):
        return kl_type
    try:
        return KL_TYPE[str(kl_type)]
    except KeyError as e:
        raise ValueError(f"未知 K 线级别: {kl_type!r}") from e


def _make_config() -> CChanConfig:
    """板块批算用的 CChanConfig。

    只固定运行模式：批量（非步进）+ 关闭数据校验（单级别无需父子对齐）。
    买卖点判据保持内核默认——板块入口不接用户配置抽屉，避免个股口径与板块
    口径混用；后续若要调参，应显式传入独立配置而不是复用 `chan_config_store`。
    """
    return CChanConfig({
        "trigger_step": False,
        "kl_data_check": False,
        "print_warning": False,
        "print_err_time": False,
    })


def _ms(ct) -> int:
    """CTime → 毫秒时间戳（与前端/chan_structure 的 t 字段同口径）。"""
    return int(ct.ts * 1000)


def _bi_summary(bi) -> dict[str, Any]:
    return {
        "begin_t": _ms(bi.get_begin_klu().time),
        "begin_price": bi.get_begin_val(),
        "end_t": _ms(bi.get_end_klu().time),
        "end_price": bi.get_end_val(),
        "dir": "UP" if bi.dir == BI_DIR.UP else "DOWN",
        "is_sure": bool(bi.is_sure),
    }


def _seg_summary(seg) -> dict[str, Any]:
    return {
        "begin_t": _ms(seg.get_begin_klu().time),
        "begin_price": seg.get_begin_val(),
        "end_t": _ms(seg.get_end_klu().time),
        "end_price": seg.get_end_val(),
        "dir": "UP" if seg.is_up() else "DOWN",
        "is_sure": bool(seg.is_sure),
    }


def _zs_summary(zs) -> dict[str, Any]:
    return {
        "begin_t": _ms(zs.begin.time),
        "end_t": _ms(zs.end.time),
        "low": float(zs.low),
        "high": float(zs.high),
        "mid": float(zs.mid),
        "is_sure": bool(zs.is_sure),
    }


def _bsp_summary(bsp) -> dict[str, Any]:
    end_klu = bsp.bi.get_end_klu()
    return {
        "time_key": ctime_to_str(end_klu.time),
        "date": ctime_to_str(end_klu.time)[:10],
        "types": [t.value for t in bsp.type],
        "type_str": bsp.type2str(),
        "is_buy": bool(bsp.is_buy),
        "price": float(end_klu.close),
        "is_sure": bool(bsp.bi.is_sure),
    }


def _latest_zs(zs_list):
    """最近中枢：优先已确认（is_sure），没有确认的就取正在形成的最后一个。"""
    items = list(zs_list)
    if not items:
        return None
    sure = [z for z in items if z.is_sure]
    return sure[-1] if sure else items[-1]


def _resolve_trade_date(trade_date, last_time: str) -> str:
    """结构快照所属交易日：显式传入优先，否则取最后一根 K 线的日期。"""
    if trade_date is None:
        return last_time[:10]
    if isinstance(trade_date, datetime):
        return trade_date.date().isoformat()
    if isinstance(trade_date, _date):
        return trade_date.isoformat()
    return str(trade_date).strip()[:10]


def compute_sector_structure(
    sector_code,
    kl_type,
    trade_date=None,
    *,
    db_path: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """算一个板块的结构快照，返回 `sector_structure` 契约行；无数据返回 None。

    参数：
        sector_code: 裸码 ``BK0995``（也接受 ``bk.BK0995`` / ``90.BK0995``）
        kl_type: ``K_DAY`` / ``K_60M`` 等（str 或 KL_TYPE）
        trade_date: 快照所属交易日；None 时取最后一根 K 线日期
        db_path: 可选 DuckDB 路径（**进程级类属性**，批算脚本单进程串行使用；
            测试用 tmp 库，生产用 ``Data/kl_store.duckdb``）

    失败开放：板块在该级别没有 K 线 → 返回 None（不中断批算）。
    """
    kline_code, bare_code = _split_sector_code(sector_code)
    lv = _resolve_kl_type(kl_type)

    if db_path is not None:
        # 与 CDuckDB.db_path 的类属性约定一致（见 DuckDBAPI 模块 docstring）。
        # ⚠️ 进程级副作用：CDuckDB.db_path 是**类属性**，这里覆盖后**不恢复**；
        # 目前唯一调用方是批算脚本（与个股灌数同路径），从 API 进程用别的
        # db_path 调用会让进程内所有 CChan 改读该库。修复留给 Task 2.8
        # （reader 层统一时改为实例级路径）。
        CDuckDB.db_path = db_path

    try:
        chan = CChan(
            code=kline_code,
            data_src=DATA_SRC,
            lv_list=[lv],
            config=_make_config(),
            autype=AUTYPE.NONE,
        )
    except (CChanException, IndexError) as e:
        # 无数据：IndexError 来自 cal_seg_and_zs 对空 lst 取 [-1]；CChanException
        # 来自自定义源初始化失败等。两者都按「该板块无结构」处理。
        log.debug("板块无可用 K 线（跳过）: %s %s -> %s", kline_code, lv.name, e)
        return None

    kl = chan[lv]
    if not kl.lst:
        return None

    last_klu = kl.lst[-1].lst[-1]
    price = float(last_klu.close)
    last_time = ctime_to_str(last_klu.time)

    bi_list = list(kl.bi_list)
    seg_list = list(kl.seg_list)
    zs_list = list(kl.zs_list)
    segzs_list = list(kl.segzs_list)
    bsp_list = list(kl.bs_point_lst.getSortedBspList())

    # 「最近中枢」优先笔中枢；笔中枢尚未形成时退回线段中枢（新板块样本短）。
    zs = _latest_zs(zs_list) or _latest_zs(segzs_list)
    last_bsp = bsp_list[-1] if bsp_list else None

    structure_json = {
        "sector_code": bare_code,
        "kline_code": kline_code,
        "kl_type": lv.name,
        "autype": AUTYPE.NONE.name,
        "klines": len(kl),
        "last_time": last_time,
        "price": price,
        "bi_count": len(bi_list),
        "seg_count": len(seg_list),
        "zs_count": len(zs_list),
        "seg_zs_count": len(segzs_list),
        "bi": [_bi_summary(b) for b in bi_list[-_RECENT_BI:]],
        "seg": [_seg_summary(s) for s in seg_list[-_RECENT_SEG:]],
        "zs": [_zs_summary(z) for z in zs_list[-_RECENT_ZS:]],
        "last_zs": _zs_summary(zs) if zs is not None else None,
        "last_bsp": _bsp_summary(last_bsp) if last_bsp is not None else None,
        "recent_bsp": [_bsp_summary(b) for b in bsp_list[-_RECENT_BSP:]],
    }

    # 结构是按**全量最新历史**算的（未传 begin/end 给 CChan）。若把结果打成
    # 另一个日期，Phase 4 按 trade_date 点查就拿到前视数据（第二轮 review 7.6 M1）。
    # 只有与最后一根 K 线同日才接受。
    _resolved_date = _resolve_trade_date(trade_date, last_time)
    if _resolved_date != last_time[:10]:
        log.warning(
            "板块 %s 最后一根 K 线是 %s，与请求日期 %s 不符；"
            "结构按全量历史计算，打上该日期会产生前视，跳过",
            bare_code,
            last_time[:10],
            _resolved_date,
        )
        return None

    return {
        "sector_code": bare_code,
        "kl_type": lv.name,
        "trade_date": _resolved_date,
        "has_bsp": last_bsp is not None,
        "bsp_types": last_bsp.type2str() if last_bsp is not None else None,
        "bsp_is_buy": bool(last_bsp.is_buy) if last_bsp is not None else None,
        # 新鲜度/确认度：Phase 4 按 bsp_date 窗口 + bsp_is_sure 过滤；
        # 只有 has_bsp 会连「三年前的买点」也当当前信号（第二轮 review C1）。
        "bsp_date": (
            ctime_to_str(last_bsp.bi.get_end_klu().time)[:10]
            if last_bsp is not None
            else None
        ),
        "bsp_is_sure": bool(last_bsp.bi.is_sure) if last_bsp is not None else None,
        "last_zs_high": float(zs.high) if zs is not None else None,
        "last_zs_low": float(zs.low) if zs is not None else None,
        "price": price,
        "structure_json": structure_json,
    }


def compute_and_persist_sector_structure(
    sector_code,
    kl_type,
    trade_date=None,
    *,
    db_path: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """计算并落 `sector_structure`（PG 不可用时仍返回计算结果，写入失败开放）。"""
    row = compute_sector_structure(
        sector_code, kl_type, trade_date, db_path=db_path
    )
    if row is None:
        return None
    # 落库失败（PG 不可达）时 row["persisted"] = False，脚本据此区分
    # 「算出来了」与「写进去了」——早期实现丢弃返回值，PG 半死时会打印
    # computed=N 却一行没写（第二轮 review 7.6 M2）。
    row["persisted"] = bool(upsert_sector_structure(row))
    return row
