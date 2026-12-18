# -*- coding: utf-8 -*-
"""因子日快照落库（Task 2.6）：``/factor/list`` 动态清单 + ``/factor/batch`` 分块采集。

设计要点（口径以 ``调研与需求分析/_raw/实测记录-phase2接口.md`` §2.10 为准）：

1. **不硬编码因子数量**：每次运行先拉 ``/factor/list/{licence}``，用当前
   返回的 ``factor_id`` / ``category`` / ``tier``；文档中 85 / 77 / 64 的
   冲突因此不会影响代码。
2. **批量只走 ``/factor/batch``（POST）**：单次上限 50 只 × 20 因子；按
   20 因子 × 50 代码切块。``trade_date`` 支持历史截面（``YYYYMMDD``），
   历史回补不调用 ``/factor/history``（单股单因子计 5 次，不可行）。
3. **失败开放**：未加购返回 403（``retryable=False``）→ 跳过整轮、记
   warning、退出码 0；不重试，也不把空结果写成 0。
4. **null 仍写行**：因子值为 ``null``（例如北向三字段按设计为空）照实存
   ``None``，以便区分「取到了但为空」与「根本没有请求」。
5. 长表不做宽表：因子清单会变，宽表 schema 无法稳定。

用法::

    export MAIRUI_LICENCE=...
    PYTHONPATH=. python Data/snapshot_factor.py --date 2026-12-11 --dry-run
    PYTHONPATH=. python Data/snapshot_factor.py --backfill-days 5
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

# 允许直接运行本脚本（免 PYTHONPATH），与 snapshot_market / sync_sector_map 一致
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ChanAnalyse.DataAPI.DuckStore import DuckStore  # noqa: E402
from ChanAnalyse.DataAPI.KLineStore import (  # noqa: E402
    DEFAULT_DB_PATH,
    KLineStore,
)
from ChanAnalyse.DataAPI.mairui_client import (  # noqa: E402
    MairuiClient,
    MairuiError,
)
from ChanAnalyse.DataAPI.mairui_fields import (  # noqa: E402
    normalize_stock_code,
    now_beijing_iso,
    num_or_none,
    today_beijing,
)

log = logging.getLogger("snapshot_factor")

#: 落库 source 字段。
SOURCE = "mairui"
#: ``/factor/batch`` 单次上限。
BATCH_TIMEOUT_SECONDS = 90.0
#: batch 循环的软截止（秒）。日终链路 ``WebAPI/tasks/eod.py`` 的
#: ``SNAPSHOT_TIMEOUT_SECONDS`` 默认 600s；200 股 × 85 因子 = 20 个 chunk，
#: 每个最坏 90s（``retries=0``）合计 1800s，不设截止必然被 kill。超截止后停止
#: 发新请求，按已有行落库 —— ``factor_daily`` 是 ``(trade_date, code, factor_id)``
#: 长表，缺行即缺席，不会被误读成 0。
BATCH_BUDGET_SECONDS = 480.0

MAX_CODES_PER_BATCH = 50
MAX_FACTORS_PER_BATCH = 20
#: 默认股池上限（与 Phase 2 计划一致：只回补股池，不做全市场）。
DEFAULT_MAX_CODES = 200
#: licence 环境变量（缺失时退出码 2）。
LICENCE_ENV = "MAIRUI_LICENCE"
#: 因子模块未加购的错误码。
_FACTOR_NOT_PURCHASED = 403

_DATE_RE = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})$")


# ---------------------------------------------------------------------------
# 纯函数：日期 / licence / 分块
# ---------------------------------------------------------------------------
def normalize_trade_date(value) -> str:
    """把 ``YYYY-MM-DD`` / ``YYYYMMDD`` 归一为 ``YYYY-MM-DD``。

    :raises ValueError: 无法解析为 8 位日期时。
    """
    match = _DATE_RE.match(str(value).strip())
    if not match:
        raise ValueError(f"无法解析的交易日：{value!r}（需要 YYYY-MM-DD 或 YYYYMMDD）")
    year, month, day = match.groups()
    return datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d")


def api_trade_date(trade_date: str) -> str:
    """落库日期 ``YYYY-MM-DD`` → 麦蕊 batch payload 的 ``YYYYMMDD``。"""
    return normalize_trade_date(trade_date).replace("-", "")


def _licence_of(client) -> str:
    """从客户端取 licence（兼容公开 ``licence`` 与私有 ``_licence``）。"""
    return str(
        getattr(client, "licence", None) or getattr(client, "_licence", "") or ""
    )


def _compact_date(raw) -> str:
    """把 ``2026-12-11`` / ``20261211`` 统一成 ``20261211``；不可解析返回 ``""``。"""
    text = str(raw or "").strip().replace("-", "")
    return text if len(text) == 8 and text.isdigit() else ""


def _bare_code(code: str) -> str:
    """项目代码 ``sz.000001`` → batch payload 的纯 6 位 ``000001``。"""
    return normalize_stock_code(code).split(".", 1)[1]


def _chunked(items: list, size: int) -> list[list]:
    """按 ``size`` 切块（保留顺序）。"""
    return [items[index:index + size] for index in range(0, len(items), size)]


def plan_batch_count(n_codes: int, n_factors: int) -> int:
    """按 50 股 × 20 因子估算 batch 请求次数（供 dry-run 打印）。"""
    if n_codes <= 0 or n_factors <= 0:
        return 0
    code_chunks = -(-n_codes // MAX_CODES_PER_BATCH)
    factor_chunks = -(-n_factors // MAX_FACTORS_PER_BATCH)
    return code_chunks * factor_chunks


def _dedupe(items) -> list:
    """去重且保留首次出现顺序。"""
    seen = set()
    out = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# 因子清单与批量采集
# ---------------------------------------------------------------------------
def fetch_factor_catalog(client) -> dict[str, dict]:
    """拉 ``/factor/list``，返回 ``{factor_id: {"category": ..., "tier": ...}}``。

    因子数量与分类完全以接口为准（不写死 85）。业务错误码（如未加购）
    转成 ``MairuiError``，由调用方决定失败开放还是上抛。

    :raises MairuiError: HTTP/业务错误，或 ``code`` 非 200 时。
    :raises ValueError: 响应结构不是对象数组时。
    """
    path = f"/factor/list/{_licence_of(client)}"
    data = client.get(path)

    if isinstance(data, dict):
        code = data.get("code")
        if code not in (None, 200):
            try:
                code_int = int(code)
            except (TypeError, ValueError):
                code_int = None
            raise MairuiError(
                f"因子清单接口返回业务错误：code={code}",
                code=code_int,
                retryable=code_int in (103, 429, 503),
            )
        entries = data.get("data")
    else:
        entries = data

    if not isinstance(entries, list):
        raise ValueError(f"因子清单响应不是数组：{type(entries).__name__}")

    catalog: dict[str, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        factor_id = entry.get("factor_id")
        if not factor_id:
            continue
        catalog[str(factor_id)] = {
            "category": entry.get("category"),
            "tier": entry.get("tier"),
        }
    if not catalog:
        log.warning("因子清单为空：/factor/list 未返回任何 factor_id")
    return catalog


def _flatten_batch(
    data,
    *,
    trade_date: str,
    factor_ids: list[str],
    catalog: dict[str, dict],
    collected_at: str,
) -> list[dict]:
    """把 ``/factor/batch`` 的 ``data.items`` 展平成 ``factor_daily`` 行。

    服务端按 code 嵌套返回；某个 code 缺某个 factor_id 时按 ``None`` 写行
    （「请求了但为空」），完全没返回的 code 不写行（避免非交易日写满 None）。
    """
    if not isinstance(data, dict):
        log.warning("因子批量响应不是对象，跳过该批：type=%s", type(data).__name__)
        return []
    code = data.get("code")
    if code not in (None, 200):
        log.warning("因子批量接口返回业务错误码 %s，跳过该批", code)
        return []

    payload = data.get("data")
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, dict):
        log.warning("因子批量响应缺少 data.items，跳过该批")
        return []

    # 服务端在 data.trade_date 回显它实际服务的日期（YYYYMMDD）。与请求不符
    # 说明服务端回落到了别的交易日（非交易日 / 数据未更新），必须跳过该批，
    # 否则会把 A 日的因子值标成 B 日，且没有任何信号能发现。
    served = None
    if isinstance(payload, dict):
        served = payload.get("trade_date")
    if served is not None:
        # 两边都归一化成 YYYYMMDD 再比：实测回显是 "20261211"，但服务端换格式
        # （带横线）时不能因此把每一批都判成不符 —— 那样整轮会静默 0 行。
        served_text = _compact_date(served)
        expected = _compact_date(trade_date)
        if served_text and served_text != expected:
            log.warning(
                "因子批量服务端交易日 %s 与请求 %s 不符，跳过该批（%d 个代码）",
                served_text,
                expected,
                len(items),
            )
            return []

    rows: list[dict] = []
    for raw_code, values in items.items():
        normalized = normalize_stock_code(raw_code)
        if normalized is None:
            log.warning("因子批量响应含无法识别的代码，跳过：%r", raw_code)
            continue
        factor_values = values if isinstance(values, dict) else {}
        for factor_id in factor_ids:
            meta = catalog.get(factor_id) or {}
            rows.append(
                {
                    "trade_date": trade_date,
                    "code": normalized,
                    "factor_id": factor_id,
                    "value": num_or_none(factor_values.get(factor_id)),
                    "category": meta.get("category"),
                    "tier": meta.get("tier"),
                    "source": SOURCE,
                    "collected_at": collected_at,
                }
            )
    return rows


def collect_factor_snapshot(
    client,
    codes: list[str],
    trade_date: str,
    factor_ids: list[str] | None = None,
    *,
    catalog: dict[str, dict] | None = None,
) -> list[dict]:
    """采集某交易日的因子截面，返回待落库的行列表。

    :param client: ``MairuiClient``（或测试替身，需有 ``get`` / ``post``）。
    :param codes: 项目代码（``sz.000001``）或可归一化的原始代码。
    :param trade_date: ``YYYY-MM-DD`` 或 ``YYYYMMDD``；payload 自动转 ``YYYYMMDD``。
    :param factor_ids: 指定因子；``None`` 表示用 ``/factor/list`` 的完整清单。
    :param catalog: 已拉取的因子清单（避免重复 GET）；``None`` 时现拉。
    :returns: ``factor_daily`` 行（含 ``trade_date/code/factor_id/value/
        category/tier/source/collected_at``）；403 未加购时返回空列表。
    """
    trade_date = normalize_trade_date(trade_date)
    api_date = api_trade_date(trade_date)

    normalized_codes: list[str] = []
    for raw in codes:
        code = normalize_stock_code(raw)
        if code is None:
            log.warning("忽略无法识别的股票代码：%r", raw)
            continue
        normalized_codes.append(code)
    normalized_codes = _dedupe(normalized_codes)
    if not normalized_codes:
        log.warning("因子快照没有可用股票代码，跳过")
        return []

    if catalog is None:
        try:
            catalog = fetch_factor_catalog(client)
        except MairuiError as exc:
            if exc.code == _FACTOR_NOT_PURCHASED:
                log.warning(
                    "因子模块未加购（403），跳过本轮 factor_daily 采集：%s", exc
                )
                return []
            raise

    if factor_ids:
        ids = _dedupe(str(item).strip() for item in factor_ids if str(item).strip())
    else:
        ids = list(catalog)
    if not ids:
        log.warning("因子清单为空且未指定 --factor-ids，跳过")
        return []

    licence = _licence_of(client)
    collected_at = now_beijing_iso()
    rows: list[dict] = []
    started = time.monotonic()
    chunks = plan_batch_count(len(normalized_codes), len(ids))
    done = 0

    try:
        for factor_chunk in _chunked(list(ids), MAX_FACTORS_PER_BATCH):
            for code_chunk in _chunked(normalized_codes, MAX_CODES_PER_BATCH):
                if time.monotonic() - started > BATCH_BUDGET_SECONDS:
                    log.warning(
                        "因子 batch 超过软截止 %.0fs：已完成 %d/%d 个 chunk，"
                        "停止发新请求（缺行即缺席，不写 0）",
                        BATCH_BUDGET_SECONDS,
                        done,
                        chunks,
                    )
                    return rows
                payload = {
                    "codes": [_bare_code(code) for code in code_chunk],
                    "factor_ids": list(factor_chunk),
                    "trade_date": api_date,
                }
                data = client.post(f"/factor/batch/{licence}", payload)
                done += 1
                rows.extend(
                    _flatten_batch(
                        data,
                        trade_date=trade_date,
                        factor_ids=list(factor_chunk),
                        catalog=catalog,
                        collected_at=collected_at,
                    )
                )
    except MairuiError as exc:
        if exc.code == _FACTOR_NOT_PURCHASED:
            # 整轮跳过：已采集的部分也丢弃，避免半轮数据落库被误读为完整截面。
            log.warning("因子模块未加购（403），跳过本轮 factor_daily 采集：%s", exc)
            return []
        raise

    return rows


# ---------------------------------------------------------------------------
# 落库
# ---------------------------------------------------------------------------
def save_factor_rows(db_path: str, rows: list[dict]) -> int:
    """把行写入 ``factor_daily``（按主键 upsert），返回写入行数。"""
    if not rows:
        return 0
    frame = pd.DataFrame(rows)
    with DuckStore(db_path) as store:
        return store.upsert("factor_daily", frame)


# ---------------------------------------------------------------------------
# 股池 / 交易日（离线优先，读 kline）
# ---------------------------------------------------------------------------
def _kline_dates(db_path: str, limit: int, end: str | None = None) -> list[str]:
    """从 ``kline`` 取最近 ``limit`` 个 K_DAY 交易日（升序）；库缺失返回空。"""
    if not KLineStore.path_available(db_path):
        return []
    store = KLineStore(db_path, read_only=True)
    try:
        if end is None:
            rows = store.execute(
                "SELECT DISTINCT substr(time_key, 1, 10) FROM kline "
                "WHERE kl_type = 'K_DAY' "
                "ORDER BY 1 DESC LIMIT ?",
                [int(limit)],
            )
        else:
            rows = store.execute(
                "SELECT DISTINCT substr(time_key, 1, 10) FROM kline "
                "WHERE kl_type = 'K_DAY' AND substr(time_key, 1, 10) <= ? "
                "ORDER BY 1 DESC LIMIT ?",
                [end, int(limit)],
            )
    finally:
        store.close()
    return sorted({row[0] for row in rows if row[0]})


def _kline_codes(db_path: str, limit: int) -> list[str]:
    """从 ``kline`` 取最近活跃的 K_DAY 代码（按最新 K 线时间倒序，最多 limit）。"""
    if not KLineStore.path_available(db_path):
        return []
    store = KLineStore(db_path, read_only=True)
    try:
        rows = store.execute(
            "SELECT code FROM kline WHERE kl_type = 'K_DAY' "
            "GROUP BY code ORDER BY max(time_key) DESC, code LIMIT ?",
            [int(limit)],
        )
    finally:
        store.close()
    return _dedupe(
        code for code in (normalize_stock_code(row[0]) for row in rows) if code
    )


def _read_codes_file(path: str) -> list[str]:
    """读股池文件：每行一个代码；逗号/制表符分隔时取首列（跳过表头）。"""
    text = Path(path).read_text(encoding="utf-8-sig")
    codes: list[str] = []
    for row in csv.reader(text.splitlines(), delimiter="\t" if "\t" in text else ","):
        if not row:
            continue
        codes.append(row[0].strip())
    return codes


def _resolve_dates(date_arg, backfill_days: int, db_path: str) -> list[str]:
    """解析待采集日期列表（升序）。

    ``--date`` 缺省时用库内最近交易日；``--backfill-days`` 从该日往回取
    N 个库内交易日（离线，不依赖交易日历服务）。
    """
    count = max(1, int(backfill_days))
    if date_arg:
        end = normalize_trade_date(date_arg)
        # 显式指定的日期就是目标（数据源自己按该日给截面）；库内是否已有该日
        # K 线与之无关。早期实现会把它改写成「库内 <= end 的最近交易日」，
        # 导致 --date 2026-12-11 实际采到 2026-12-04。
        if count == 1:
            return [end]
        dates = _kline_dates(db_path, count, end=end)
        return dates or [end]
    dates = _kline_dates(db_path, count)
    return dates or [today_beijing().isoformat()]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="采集麦蕊因子日快照并写入 DuckDB factor_daily 表"
    )
    parser.add_argument(
        "--date",
        help="交易日（YYYY-MM-DD 或 YYYYMMDD）；缺省取库内最近交易日",
    )
    parser.add_argument(
        "--codes-file",
        help="股池文件（每行一个代码）；缺省从 DuckDB kline 读 K_DAY 代码（最多 200 只）",
    )
    parser.add_argument(
        "--db-path",
        default=DEFAULT_DB_PATH,
        help=f"DuckDB 路径（默认 {DEFAULT_DB_PATH}）",
    )
    parser.add_argument(
        "--backfill-days",
        type=int,
        default=1,
        help="从 --date 往回采集 N 个交易日（默认 1）",
    )
    parser.add_argument(
        "--factor-ids",
        help="逗号分隔的因子 ID；缺省使用 /factor/list 的完整清单",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只采集并打印请求次数/覆盖率，不写库",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行入口；返回进程退出码（0 成功/失败开放，1 请求失败，2 配置错误）。"""
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    licence = os.environ.get(LICENCE_ENV, "").strip()
    if not licence:
        log.error("未配置 %s，无法采集因子快照", LICENCE_ENV)
        return 2

    if args.backfill_days < 1:
        log.error("--backfill-days 必须 >= 1：%s", args.backfill_days)
        return 2

    codes = (
        _read_codes_file(args.codes_file)
        if args.codes_file
        else _kline_codes(args.db_path, DEFAULT_MAX_CODES)
    )
    normalized = _dedupe(
        code for code in (normalize_stock_code(raw) for raw in codes) if code
    )[:DEFAULT_MAX_CODES]
    if not normalized:
        log.error("没有可用股票代码（检查 --codes-file 或 DuckDB kline 表）")
        return 2

    dates = _resolve_dates(args.date, args.backfill_days, args.db_path)
    log.info(
        "factor_daily 采集：codes=%d dates=%s db=%s dry_run=%s",
        len(normalized),
        dates[0] if len(dates) == 1 else f"{dates[0]}..{dates[-1]}（{len(dates)} 天）",
        args.db_path,
        args.dry_run,
    )

    # /factor/batch 20 因子 × 50 股服务端计算常超 5 秒（实测 ReadTimeout），
    # 本脚本专用长超时客户端；get 类端点同样受益（全市场快照亦可能偏慢）。
    # retries=0：batch 单批超时可达 90s，内层 3 次重试 + 退避最坏约 395s；
    # 20 个 chunk 会撑爆 EOD 的 600s 上限，因此由脚本自己决定放弃而不是客户端重试。
    client = MairuiClient(
        licence, timeout=BATCH_TIMEOUT_SECONDS, retries=0
    )
    try:
        catalog = fetch_factor_catalog(client)
    except MairuiError as exc:
        if exc.code == _FACTOR_NOT_PURCHASED:
            log.warning("因子模块未加购（403），跳过本轮 factor_daily 采集：%s", exc)
            return 0
        log.error("拉取因子清单失败：%s", exc)
        return 1

    if args.factor_ids:
        factor_ids = _dedupe(
            item.strip() for item in args.factor_ids.split(",") if item.strip()
        )
    else:
        factor_ids = list(catalog)
    unknown = [factor_id for factor_id in factor_ids if factor_id not in catalog]
    if unknown:
        log.warning("以下因子不在 /factor/list 中，category/tier 将为空：%s", unknown)
    if not factor_ids:
        log.error("因子清单为空且未指定 --factor-ids")
        return 2

    requests_per_day = plan_batch_count(len(normalized), len(factor_ids))
    log.info(
        "因子清单 %d 个（本次请求 %d 个），每日 batch 请求约 %d 次",
        len(catalog),
        len(factor_ids),
        requests_per_day,
    )

    written = 0
    for trade_date in dates:
        try:
            rows = collect_factor_snapshot(
                client,
                normalized,
                trade_date,
                factor_ids=factor_ids,
                catalog=catalog,
            )
        except MairuiError as exc:
            if exc.code == _FACTOR_NOT_PURCHASED:
                log.warning(
                    "因子模块未加购（403），跳过本轮 factor_daily 采集：%s", exc
                )
                return 0
            log.error("采集 %s 因子快照失败：%s", trade_date, exc)
            return 1

        values = [row["value"] for row in rows]
        coverage = (
            sum(1 for value in values if value is not None) / len(values)
            if values
            else 0.0
        )
        log.info(
            "%s：请求 %d 次，%d 行，取值覆盖率 %.1f%%",
            trade_date,
            requests_per_day,
            len(rows),
            coverage * 100,
        )
        if args.dry_run:
            continue
        written += save_factor_rows(args.db_path, rows)

    if args.dry_run:
        log.info("dry-run 完成：未写入数据库")
    else:
        log.info("factor_daily 写入完成：%d 行", written)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
