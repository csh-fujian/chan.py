# -*- coding: utf-8 -*-
"""Phase 7 真机「窗口竞速」采集（仅本机验证用，不提交）。

东财对 `/api/qt/*` 有很短的请求配额：窗口内能做几个请求，随后连接重置。
策略：
- 每 5 分钟静默后尝试一轮（IPv6 / IPv4 交替）；
- 列表用 ``pz=500`` 把请求数压到最少；
- 每步成功即落缓存/落库，不做回滚；下一窗口只补未完成的部分；
- 三件套（concept 列表、industry 列表、BK0995 日线）齐了才跑 7.5/7.6。
"""

from __future__ import annotations

import json
import socket
import sys
import time
import traceback
from pathlib import Path

import urllib3.util.connection as u3c

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ChanAnalyse.DataAPI.KLineStore import KLineStore  # noqa: E402
from Data.eastmoney_kline import (  # noqa: E402
    fetch_sector_klines,
    ingest_sector_kline,
)
from Data.eastmoney_sectors import (  # noqa: E402
    fetch_sector_list,
    load_sector_list,
    save_sector_list,
)
from WebAPI.data.providers.eastmoney_client import EastmoneyClient  # noqa: E402

LOG = ROOT / "Log" / "p7_race.log"
CPATH = ROOT / "Data" / "eastmoney_concepts.json"
IPATH = ROOT / "Data" / "eastmoney_industries.json"
DB = ROOT / "Data" / "kl_store.duckdb"


def log(msg: str) -> None:
    line = f"{time.strftime('%F %T')} {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as fp:
        fp.write(line + "\n")


def use_family(fam) -> None:
    u3c.allowed_gai_family = lambda: fam


def list_rows(path: Path, kind: str) -> list[dict] | None:
    rows = load_sector_list(str(path), kind)
    if rows and len(rows) > 100:
        return rows
    return None


def kline_rows() -> int:
    import duckdb

    try:
        con = duckdb.connect(str(DB), read_only=True)
        try:
            return con.execute(
                "select count(*) from kline where code='bk.BK0995'"
            ).fetchone()[0]
        finally:
            con.close()
    except Exception:
        return 0


def done() -> bool:
    return bool(list_rows(CPATH, "concept")) and bool(list_rows(IPATH, "industry")) and kline_rows() > 0


def attempt(fam) -> None:
    use_family(fam)
    client = EastmoneyClient(
        min_interval=2.0, timeout=10.0, max_retries=0, force_ipv4=False
    )

    if not list_rows(CPATH, "concept"):
        stats: dict = {}
        # pz=5000（akshare 同款惯例）：服务端若支持，一页返回全部 576 个；
        # 第二页为空即 complete=True，共 2 个请求。若被限成 100/页，max_pages=8
        # 仍能翻完（7 个请求），不会死循环。
        rows = fetch_sector_list(
            "concept", client=client, page_size=5000, max_pages=8, stats=stats
        )
        if rows and stats.get("complete"):
            save_sector_list(str(CPATH), "concept", rows, complete=True)
            log(f"concept saved {len(rows)}")
        else:
            log(f"concept incomplete rows={len(rows)} stats={stats}")
            if not rows:
                return

    if not list_rows(IPATH, "industry"):
        stats = {}
        rows = fetch_sector_list(
            "industry", client=client, page_size=5000, max_pages=8, stats=stats
        )
        if rows and stats.get("complete"):
            save_sector_list(str(IPATH), "industry", rows, complete=True)
            log(f"industry saved {len(rows)}")
        else:
            log(f"industry incomplete rows={len(rows)} stats={stats}")
            if not rows:
                return

    if kline_rows() == 0:
        data = fetch_sector_klines(
            ["BK0995"], 101, "20200101", time.strftime("%Y%m%d"), client=client
        )
        rows = data.get("BK0995") or []
        if not rows:
            log("kline empty")
            return
        n = ingest_sector_kline(rows, "BK0995", 101, KLineStore(str(DB)))
        log(f"kline rows={len(rows)} written={n}")


def finalize() -> None:
    import importlib.util

    log("=== all data ready, run 7.5/7.6 ===")
    spec = importlib.util.spec_from_file_location(
        "check_sector_code_map", ROOT / "Script" / "check_sector_code_map.py"
    )
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    rc = check.main(["--report", str(ROOT / "Data" / "sector_code_map_report.json")])
    log(f"7.5 rc={rc}")

    from Data import compute_sector_structure

    rc = compute_sector_structure.main(["--codes", "BK0995", "--kl-type", "K_DAY"])
    log(f"7.6 rc={rc}")

    import duckdb
    import psycopg2

    con = duckdb.connect(str(DB), read_only=True)
    log("duckdb: " + repr(con.execute(
        "select code,kl_type,autype,source,count(*),min(time_key),max(time_key) "
        "from kline where code='bk.BK0995' group by all").fetchall()))
    con.close()

    c = psycopg2.connect(host="127.0.0.1", port=5432, user="postgres",
                         password="postgres", dbname="chan")
    cur = c.cursor()
    cur.execute(
        "select sector_code,kl_type,trade_date,has_bsp,bsp_date,bsp_is_sure,"
        "last_zs_high,last_zs_low,price,structure_json->>'klines' "
        "from sector_structure where sector_code='BK0995'"
    )
    log("pg: " + repr(cur.fetchall()))
    c.close()


with open(LOG, "a", encoding="utf-8") as fp:
    fp.write("\n=== new run (hourly) ===\n")
log("race start (hourly, up to 14h)")

for rnd in range(1, 15):
    if done():
        break
    fam = socket.AF_INET6 if rnd % 2 == 1 else socket.AF_INET
    log(f"round {rnd} family={'v6' if fam == socket.AF_INET6 else 'v4'} "
        f"have(concept={bool(list_rows(CPATH,'concept'))},"
        f"industry={bool(list_rows(IPATH,'industry'))},bk={kline_rows()})")
    try:
        attempt(fam)
    except Exception:
        log("attempt error:\n" + traceback.format_exc(limit=3))
    if done():
        break
    time.sleep(3600)

if not done():
    log("GAVE UP")
    sys.exit(1)

finalize()
log("race done")
