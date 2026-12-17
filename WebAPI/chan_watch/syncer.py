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
        return res
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
