# -*- coding: utf-8 -*-
"""
缠论监测 K 线同步器：
1. ``sync_target_period``：盘中在缠论分析前，按需同步绑定指数与个股的 5m / 15m / 30m K 线到 DuckDB；
   统一走 ``CMairui``（指数自动分流到 ``/hsindex/history/``），避免 ``/hsstock/today`` 对指数代码
   返回同名股票价格。
2. ``build_eod_rest_ingest_config`` / ``run_eod_rest_kl_ingest``：收盘后同步其余未绑定盘中监测的股票
   全周期（及已监测标的的日/周/月/60m）K 线数据。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pandas as pd

from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE
from ChanAnalyse.Common.func_util import is_index_code
from ChanAnalyse.DataAPI.IngestUtil import klu_to_row, validate
from ChanAnalyse.DataAPI.KLineStore import KLineStore
from ChanAnalyse.DataAPI.MairuiAPI import CMairui

from ..chan_service import PERIOD_MAP, _duckdb_path

log = logging.getLogger("chan_watch.syncer")

_BEIJING_TZ = timezone(timedelta(hours=8))
_PERIOD_MINUTES: dict[str, int] = {"5m": 5, "15m": 15, "30m": 30, "60m": 60}
_FIRST_BAR_SUFFIX: dict[str, str] = {
    "5m": "09:35:00",
    "15m": "09:45:00",
    "30m": "10:00:00",
    "60m": "10:30:00",
}
_60M_BAR_SLOTS: tuple[tuple[int, int], ...] = ((10, 30), (11, 30), (14, 0), (15, 0))
try:
    CHAN_WATCH_SYNC_RETRY_SECONDS = max(
        0.0, float(os.environ.get("CHAN_WATCH_SYNC_RETRY_SECONDS", "10"))
    )
except ValueError:
    CHAN_WATCH_SYNC_RETRY_SECONDS = 10.0


def _now_bj() -> datetime:
    return datetime.now(_BEIJING_TZ)


def _filter_closed_bar_df(df: pd.DataFrame, now_bj: datetime) -> pd.DataFrame:
    if df.empty:
        return df
    cutoff = now_bj.strftime("%Y-%m-%d %H:%M:%S")
    today_prefix = now_bj.strftime("%Y-%m-%d")
    tk = df["time_key"].astype(str)
    mask = (tk <= cutoff) & ~(
        tk.str.startswith(today_prefix)
        & (tk.str.endswith("09:30:00") | tk.str.endswith("13:00:00"))
    )
    return df[mask]


def _expected_bar_time(period: str, now_bj: datetime) -> Optional[str]:
    """返回当前时刻在 A 股交易时段内期望的最新已收盘 bar 时间戳（YYYY-MM-DD HH:MM:00）。"""
    mins = _PERIOD_MINUTES.get(period)
    if not mins:
        return None
    dt = now_bj.astimezone(_BEIJING_TZ)
    if dt.weekday() >= 5:
        return None
    hm = dt.hour * 60 + dt.minute
    if period == "60m":
        if not ((9 * 60 + 35) <= hm <= (11 * 60 + 35) or (13 * 60 + 5) <= hm <= (15 * 60 + 5)):
            return None
        cap = (11, 30) if hm <= (11 * 60 + 35) else (15, 0)
        candidates = [(h, m) for (h, m) in _60M_BAR_SLOTS if (h, m) <= (dt.hour, dt.minute) and (h, m) <= cap]
        if not candidates:
            return None
        bh, bm = candidates[-1]
        return dt.replace(hour=bh, minute=bm, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:00")
    if (9 * 60 + 35) <= hm <= (11 * 60 + 35):
        slot_dt = dt.replace(minute=(dt.minute // mins) * mins, second=0, microsecond=0)
    elif (13 * 60 + 5) <= hm <= (15 * 60 + 5):
        slot_dt = dt.replace(minute=(dt.minute // mins) * mins, second=0, microsecond=0)
    else:
        return None
    slot_hm = slot_dt.hour * 60 + slot_dt.minute
    if slot_hm in (9 * 60 + 30, 13 * 60):
        return None
    if slot_hm > 11 * 60 + 30 and hm < 13 * 60:
        slot_dt = slot_dt.replace(hour=11, minute=30)
    if slot_hm > 15 * 60:
        slot_dt = slot_dt.replace(hour=15, minute=0)
    return slot_dt.strftime("%Y-%m-%d %H:%M:00")


def _should_retry_stale(
    code: str,
    period: str,
    latest_time: Optional[str],
    expected_bar_time: str,
    today_str: str,
) -> bool:
    if latest_time is not None and latest_time >= expected_bar_time:
        return False
    if latest_time and latest_time.startswith(today_str):
        return True
    if is_index_code(code):
        return True
    first_suffix = _FIRST_BAR_SUFFIX.get(period)
    return bool(first_suffix and expected_bar_time.endswith(first_suffix))


def sync_target_period(
    code: str,
    period: str,
    *,
    now: Optional[datetime] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """同步单只标的指定分钟周期（5m / 15m / 30m）的已收盘 K 线至 DuckDB。"""
    kl_type = PERIOD_MAP.get(period)
    if kl_type is None or kl_type.value >= KL_TYPE.K_DAY.value:
        return {"ok": False, "code": code, "period": period, "synced_rows": 0, "reason": "unsupported_period"}

    if not os.environ.get("MAIRUI_LICENCE"):
        return {"ok": False, "code": code, "period": period, "synced_rows": 0, "reason": "no_licence"}

    now_bj = (now or _now_bj()).astimezone(_BEIJING_TZ)
    today_str = now_bj.strftime("%Y-%m-%d")
    target_db = db_path or _duckdb_path()
    autype = AUTYPE.NONE
    expected_bt = _expected_bar_time(period, now_bj)

    try:
        with KLineStore(target_db) as store:
            wm = store.max_time_key(code, kl_type.name, autype.name)
            if wm:
                wm_date = str(wm)[:10]
                if wm_date < today_str:
                    begin_date = (
                        datetime.strptime(wm_date, "%Y-%m-%d") - timedelta(days=1)
                    ).strftime("%Y-%m-%d")
                else:
                    begin_date = today_str
            else:
                begin_date = (now_bj - timedelta(days=30)).strftime("%Y-%m-%d")

            def _fetch_valid_df() -> tuple[pd.DataFrame, Optional[str]]:
                klus = list(
                    CMairui(
                        code=code,
                        k_type=kl_type,
                        begin_date=begin_date,
                        end_date=today_str,
                        autype=autype,
                    ).get_kl_data()
                )
                if not klus:
                    return pd.DataFrame(), wm
                raw_rows = [klu_to_row(k, code, kl_type, autype, source="mairui") for k in klus]
                df = pd.DataFrame(raw_rows)
                closed_df = _filter_closed_bar_df(df, now_bj)
                if closed_df.empty:
                    return pd.DataFrame(), wm
                vdf, rejected, warns = validate(closed_df)
                for w in warns:
                    log.debug("[%s/%s] %s", code, period, w)
                if rejected:
                    log.warning("[%s/%s] 过滤 %d 条异常分钟 K 线", code, period, rejected)
                if vdf.empty:
                    return pd.DataFrame(), wm
                return vdf, str(vdf["time_key"].max())

            valid_df, latest_time = _fetch_valid_df()
            if (
                expected_bt
                and CHAN_WATCH_SYNC_RETRY_SECONDS > 0
                and _should_retry_stale(code, period, latest_time, expected_bt, today_str)
            ):
                log.debug(
                    "[%s/%s] 上游尚未产出 %s（当前最新 %s），等待 %.1fs 后重试一次",
                    code,
                    period,
                    expected_bt,
                    latest_time,
                    CHAN_WATCH_SYNC_RETRY_SECONDS,
                )
                time.sleep(CHAN_WATCH_SYNC_RETRY_SECONDS)
                retry_df, retry_latest = _fetch_valid_df()
                if not retry_df.empty and (
                    latest_time is None or (retry_latest is not None and retry_latest >= latest_time)
                ):
                    valid_df = retry_df
                    latest_time = retry_latest

            if valid_df.empty:
                return {
                    "ok": True,
                    "code": code,
                    "period": period,
                    "synced_rows": 0,
                    "latest_time": wm,
                    "expected_time": expected_bt,
                    "is_fresh": bool(expected_bt is None or (wm and str(wm) >= expected_bt)),
                }

            store.upsert(valid_df)
            latest_time = str(valid_df["time_key"].max())
            return {
                "ok": True,
                "code": code,
                "period": period,
                "synced_rows": int(len(valid_df)),
                "latest_time": latest_time,
                "expected_time": expected_bt,
                "is_fresh": bool(expected_bt is None or latest_time >= expected_bt),
            }
    except Exception as exc:  # noqa: BLE001
        log.warning("同步盘中 K 线失败 code=%s period=%s: %s", code, period, exc)
        return {
            "ok": False,
            "code": code,
            "period": period,
            "synced_rows": 0,
            "error": str(exc),
        }


def build_eod_rest_ingest_config(
    monitored_codes: set[str],
    *,
    db_path: Optional[str] = None,
    all_codes: Optional[list[str]] = None,
) -> tuple[str, dict[str, int]]:
    """生成收盘后其余股票（及已监测标的的日/周/月/60m）增量灌数临时配置，返回 (path, stats)。"""
    from ..signals import kl_reader
    from ..tasks import eod

    codes = list(all_codes) if all_codes is not None else list(kl_reader.list_daily_codes() or [])
    target_db = db_path if db_path is not None else eod._db_path()
    monitored = {c for c in monitored_codes if c}
    rest_codes = [c for c in codes if c not in monitored]
    monitored_present = [c for c in codes if c in monitored]

    stocks_cfg: list[dict[str, Any]] = []
    for code in rest_codes:
        stocks_cfg.append({"code": code, "kl_types": ["K_DAY", "K_WEEK", "K_MON"], "autypes": ["QFQ"]})
        stocks_cfg.append(
            {"code": code, "kl_types": ["K_5M", "K_15M", "K_30M", "K_60M"], "autypes": ["NONE"]}
        )
    for code in monitored_present:
        stocks_cfg.append({"code": code, "kl_types": ["K_DAY", "K_WEEK", "K_MON"], "autypes": ["QFQ"]})

    cfg: dict[str, Any] = {
        "db_path": target_db,
        "begin": None,
        "end": None,
        "full": False,
        "chunk_days": None,
        "check_gaps": False,
        "poll_interval_seconds": eod.POLL_INTERVAL_SECONDS,
        "trading_sessions": eod.TRADING_SESSIONS,
        "request_interval_seconds": eod.REQUEST_INTERVAL_SECONDS,
        "retry_attempts": eod.RETRY_ATTEMPTS,
        "max_consecutive_failures": eod.MAX_CONSECUTIVE_FAILURES,
        "defaults": {"autype": "QFQ"},
        "stocks": stocks_cfg,
    }
    if os.environ.get("MAIRUI_LICENCE"):
        cfg["source"] = "mairui"

    fd, path = tempfile.mkstemp(prefix="kl_ingest_eod_rest_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False)
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise

    stats = {
        "total_codes": len(codes),
        "rest_codes": len(rest_codes),
        "monitored_codes": len(monitored_present),
    }
    return path, stats


_EXPECTED_DAILY_BAR_COUNTS: dict[str, tuple[str, int]] = {
    "5m": ("K_5M", 48),
    "15m": ("K_15M", 16),
    "30m": ("K_30M", 8),
    "60m": ("K_60M", 4),
}


def _invalidate_recompute_cursors(
    keys: list[tuple[str, str, str]],
    target_date: str,
) -> int:
    """删除 PG ``recompute_cursor``（及 ``chan_stable_prefix`` 缓存）中受影响的记录。

    删除游标可迫使 ``incremental_engine.recompute_stock`` 跳过带脏 bar 的旧
    ``chan_snapshot`` 而走干净全量重算；同步删除 ``chan_stable_prefix`` 可避免
    ``/api/klines`` 因末根时间戳未变而命中旧缓存。PG 不可用时只告警不抛错。
    """
    if not keys:
        return 0
    from ..config import PG_DSN

    if not PG_DSN:
        return 0
    try:
        import psycopg2
    except ImportError:
        return 0

    day = str(target_date)[:10]
    deleted = 0
    try:
        conn = psycopg2.connect(PG_DSN)
        try:
            with conn.cursor() as cur:
                # 去重后按 (code, kl_type, autype) 分批删，避免超长 SQL
                unique_keys = list(dict.fromkeys(keys))
                batch_size = 500
                for i in range(0, len(unique_keys), batch_size):
                    batch = unique_keys[i : i + batch_size]
                    codes = [k[0] for k in batch]
                    kl_types = [k[1] for k in batch]
                    autypes = [k[2] for k in batch]
                    cur.execute(
                        """
                        DELETE FROM recompute_cursor rc
                        USING unnest(%s::text[], %s::text[], %s::text[])
                            AS t(code, kl_type, autype)
                        WHERE rc.code = t.code
                          AND rc.kl_type = t.kl_type
                          AND rc.autype = t.autype
                          AND rc.last_processed_time >= %s
                        """,
                        (codes, kl_types, autypes, day),
                    )
                    deleted += int(cur.rowcount or 0)
            conn.commit()
            try:
                with conn.cursor() as cur:
                    pair_keys = list(dict.fromkeys((k[0], k[1]) for k in unique_keys))
                    for i in range(0, len(pair_keys), batch_size):
                        batch = pair_keys[i : i + batch_size]
                        cur.execute(
                            """
                            DELETE FROM chan_stable_prefix c
                            USING unnest(%s::text[], %s::text[]) AS t(code, kl_type)
                            WHERE c.code = t.code AND c.kl_type = t.kl_type
                            """,
                            ([p[0] for p in batch], [p[1] for p in batch]),
                        )
                conn.commit()
            except Exception as cache_exc:  # noqa: BLE001
                conn.rollback()
                log.warning("清理 chan_stable_prefix 缓存失败（忽略）: %s", cache_exc)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("清理 recompute_cursor 失败 (day=%s, keys=%d): %s", day, len(keys), exc)
        return 0
    return deleted


def backfill_incomplete_monitored_minutes(
    monitored_codes: set[str] | list[str],
    target_date: str,
    *,
    db_path: Optional[str] = None,
    invalidate_cursors: bool = True,
) -> dict[str, Any]:
    """检查并补齐已监测标的在 ``target_date`` 当日缺失的尾根分钟 K 线。"""
    day = str(target_date)[:10]
    codes = sorted({str(c).strip() for c in (monitored_codes or []) if str(c or "").strip()})
    if not codes:
        return {
            "target_date": day,
            "checked": 0,
            "incomplete": 0,
            "backfilled": [],
            "failed": [],
            "cursors_invalidated": 0,
        }

    target_db = db_path or _duckdb_path()
    day_start = f"{day} 00:00:00"
    day_end = f"{day} 23:59:59"
    expected_last = f"{day} 15:00:00"

    counts_map: dict[tuple[str, str], tuple[int, Optional[str]]] = {}
    with KLineStore(target_db, read_only=True) as store:
        ph = ", ".join(["?"] * len(codes))
        kl_names = [v[0] for v in _EXPECTED_DAILY_BAR_COUNTS.values()]
        kph = ", ".join(["?"] * len(kl_names))
        rows = store.execute(
            f"""
            SELECT code, kl_type, COUNT(*) AS cnt, MAX(time_key) AS max_tk
            FROM kline
            WHERE code IN ({ph})
              AND kl_type IN ({kph})
              AND autype = 'NONE'
              AND time_key >= ? AND time_key <= ?
            GROUP BY code, kl_type
            """,
            [*codes, *kl_names, day_start, day_end],
        )
        for code, kl_name, cnt, max_tk in rows:
            counts_map[(str(code), str(kl_name))] = (int(cnt), str(max_tk) if max_tk else None)

    missing_targets: list[tuple[str, str, str]] = []
    for code in codes:
        for period, (kl_name, expected_cnt) in _EXPECTED_DAILY_BAR_COUNTS.items():
            cnt, max_tk = counts_map.get((code, kl_name), (0, None))
            if cnt < expected_cnt or (max_tk is None or max_tk < expected_last):
                missing_targets.append((code, period, kl_name))

    backfilled: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    invalidated_keys: list[tuple[str, str, str]] = []

    for code, period, kl_name in missing_targets:
        res = sync_target_period(code, period, db_path=target_db)
        if res.get("ok"):
            backfilled.append(
                {
                    "code": code,
                    "period": period,
                    "synced_rows": int(res.get("synced_rows") or 0),
                    "latest_time": res.get("latest_time"),
                }
            )
            invalidated_keys.append((code, kl_name, AUTYPE.NONE.name))
        else:
            failed.append(
                {
                    "code": code,
                    "period": period,
                    "error": res.get("error") or res.get("reason") or "failed",
                }
            )

    cursors_invalidated = (
        _invalidate_recompute_cursors(invalidated_keys, day)
        if invalidate_cursors and invalidated_keys
        else 0
    )
    if missing_targets:
        log.info(
            "监测标的分钟线盘后补缺 day=%s incomplete=%d backfilled=%d failed=%d cursors_invalidated=%d",
            day,
            len(missing_targets),
            len(backfilled),
            len(failed),
            cursors_invalidated,
        )
    return {
        "target_date": day,
        "checked": len(codes) * len(_EXPECTED_DAILY_BAR_COUNTS),
        "incomplete": len(missing_targets),
        "backfilled": backfilled,
        "failed": failed,
        "cursors_invalidated": cursors_invalidated,
    }


def reconcile_daily_from_60m(
    target_date: str,
    *,
    db_path: Optional[str] = None,
    invalidate_cursors: bool = True,
) -> dict[str, Any]:
    """用 ``target_date`` 当日完整的 4 根 ``K_60M`` 校验并修复缺失/截断的 ``K_DAY``。

    应对麦蕊日线接口偶发冻结在盘中快照（如成交量截断 < 全天 90%、或收盘价与 15:00
    严重偏离且伴随高低点/成交量不一致）或个别指数缺失当日日线的场景。
    """
    day = str(target_date)[:10]
    day_start = f"{day} 00:00:00"
    day_end = f"{day} 23:59:59"
    expected_60m_last = f"{day} 15:00:00"
    target_db = db_path or _duckdb_path()

    with KLineStore(target_db) as store:
        rows = store.execute(
            """
            WITH m AS (
                SELECT code,
                       arg_min(open, time_key) AS m_open,
                       MAX(high) AS m_high,
                       MIN(low) AS m_low,
                       arg_max(close, time_key) AS m_close,
                       SUM(volume) AS m_volume,
                       SUM(turnover) AS m_turnover,
                       COUNT(*) AS m_cnt,
                       MAX(time_key) AS m_max_tk
                FROM kline
                WHERE kl_type = 'K_60M'
                  AND autype = 'NONE'
                  AND time_key >= ? AND time_key <= ?
                  AND code NOT LIKE 'bk.%%'
                GROUP BY code
                HAVING COUNT(*) = 4 AND MAX(time_key) = ?
            ),
            d AS (
                SELECT code, open, high, low, close, volume, turnover, turnover_rate
                FROM kline
                WHERE kl_type = 'K_DAY'
                  AND autype = 'QFQ'
                  AND time_key = ?
            )
            SELECT m.code,
                   m.m_open, m.m_high, m.m_low, m.m_close, m.m_volume, m.m_turnover,
                   d.close AS d_close, d.high AS d_high, d.low AS d_low,
                   d.volume AS d_volume, d.turnover_rate AS d_turnover_rate
            FROM m
            LEFT JOIN d ON m.code = d.code
            ORDER BY m.code
            """,
            [day_start, day_end, expected_60m_last, day_start],
        )

        to_upsert: list[dict[str, Any]] = []
        missing_filled = 0
        corrupted_fixed = 0
        repaired_codes: list[str] = []

        for (
            code,
            m_open, m_high, m_low, m_close, m_volume, m_turnover,
            d_close, d_high, d_low, d_volume, d_turnover_rate,
        ) in rows:
            if m_open is None or m_high is None or m_low is None or m_close is None:
                continue
            m_o = float(m_open)
            m_h = max(float(m_high), m_o, float(m_close))
            m_l = min(float(m_low), m_o, float(m_close))
            m_c = float(m_close)
            m_v = float(m_volume or 0.0)
            m_t = float(m_turnover) if m_turnover is not None else None

            is_missing = d_close is None
            need_fix = False
            if is_missing:
                need_fix = True
            else:
                dc = float(d_close)
                dh = float(d_high) if d_high is not None else dc
                dl = float(d_low) if d_low is not None else dc
                dv = float(d_volume) if d_volume is not None else None
                vol_truncated = m_v > 0 and (dv is None or dv < m_v * 0.90)
                close_tol = max(0.02, abs(m_c) * 0.001)
                close_diverged = abs(dc - m_c) > close_tol and (
                    dh < m_h - 0.02
                    or dl > m_l + 0.02
                    or (m_v > 0 and (dv is None or abs(dv - m_v) > m_v * 0.05))
                )
                need_fix = vol_truncated or close_diverged

            if not need_fix:
                continue

            if is_missing:
                missing_filled += 1
            else:
                corrupted_fixed += 1
            repaired_codes.append(str(code))
            to_upsert.append(
                {
                    "code": str(code),
                    "kl_type": KL_TYPE.K_DAY.name,
                    "autype": AUTYPE.QFQ.name,
                    "time_key": day_start,
                    "open": round(m_o, 4),
                    "high": round(m_h, 4),
                    "low": round(m_l, 4),
                    "close": round(m_c, 4),
                    "volume": m_v,
                    "turnover": round(m_t, 2) if m_t is not None else None,
                    "turnover_rate": float(d_turnover_rate) if d_turnover_rate is not None else None,
                    "source": "mairui_60m_agg",
                }
            )

        if to_upsert:
            store.upsert(pd.DataFrame(to_upsert))

    cursors_invalidated = 0
    if invalidate_cursors and repaired_codes:
        cursors_invalidated = _invalidate_recompute_cursors(
            [(c, KL_TYPE.K_DAY.name, AUTYPE.QFQ.name) for c in repaired_codes],
            day,
        )

    log.info(
        "日线 60m 对账修复完成 day=%s checked=%d repaired=%d (missing=%d corrupted=%d) cursors_invalidated=%d",
        day,
        len(rows),
        len(repaired_codes),
        missing_filled,
        corrupted_fixed,
        cursors_invalidated,
    )
    return {
        "target_date": day,
        "checked": len(rows),
        "repaired": len(repaired_codes),
        "missing_filled": missing_filled,
        "corrupted_fixed": corrupted_fixed,
        "cursors_invalidated": cursors_invalidated,
        "sample_codes": repaired_codes[:10],
    }


def run_eod_rest_kl_ingest(
    run_id: int = 0,
    *,
    monitored_codes: Optional[set[str]] = None,
) -> dict[str, Any]:
    """收盘后同步其余股票的全周期 K 线及已监测标的的高级别/60m K 线。"""
    from ..tasks import eod

    _ = run_id
    monitored = set(monitored_codes or set())
    path, stats = build_eod_rest_ingest_config(monitored)
    try:
        if stats["total_codes"] == 0:
            return {"skipped": "DuckDB 无可同步标的", **stats}
        cmd = [sys.executable, "Data/download_kl.py", "--config", path]
        timeout_sec = int(os.environ.get("CHAN_WATCH_EOD_REST_TIMEOUT", "7200"))
        proc = subprocess.run(
            cmd,
            cwd=str(eod.REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            env=eod._ingest_env(),
        )
        res = {
            "returncode": proc.returncode,
            "stdout_tail": (proc.stdout or "")[-2000:],
            "stderr_tail": (proc.stderr or "")[-2000:],
            **stats,
        }
        if proc.returncode != 0:
            raise RuntimeError(
                "收盘其余股票灌数退出码 %s: %s"
                % (proc.returncode, res["stderr_tail"] or res["stdout_tail"])
            )

        today_str = _now_bj().strftime("%Y-%m-%d")
        try:
            res["monitored_minute_backfill"] = backfill_incomplete_monitored_minutes(
                monitored, today_str
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("监测标的分钟线盘后补缺失败（不阻断主同步）: %s", exc)
            res["monitored_minute_backfill"] = {"error": str(exc)}
        try:
            res["daily_reconcile"] = reconcile_daily_from_60m(
                today_str, invalidate_cursors=True
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("日线 60m 对账修复失败（不阻断主同步）: %s", exc)
            res["daily_reconcile"] = {"error": str(exc)}

        return res
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
