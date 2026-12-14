# -*- coding: utf-8 -*-
"""Phase 7 真机验证 driver（仅本机验证用，不提交）。

背景：东财对本机 IPv4 出口的 `/api/qt/*` 做了 URI 级拦截（连接重置，持续 5h+），
而 IPv6 出口正常。生产默认仍按计划强制 IPv4（`EASTMONEY_FORCE_IPV4=1`）；
本 driver 仅把 urllib3 的地址族钩子指到 AF_INET6，以完成真机取数验证。

运行：
    EASTMONEY_FORCE_IPV4=0 PG_DSN="host=... dbname=chan" \
        PYTHONPATH=. .venv/Scripts/python.exe Log/p7_verify_v6.py
"""

import os
import socket
import sys

# 必须在任何 requests 调用前替换地址族钩子。
import urllib3.util.connection as _u3c

_u3c.allowed_gai_family = lambda: socket.AF_INET6

from Data import eastmoney_kline, eastmoney_sectors  # noqa: E402
from Data import compute_sector_structure  # noqa: E402
import importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "check_sector_code_map", ROOT / "Script" / "check_sector_code_map.py"
)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


def main() -> int:
    print("=== 7.2 concept ===", flush=True)
    rc = eastmoney_sectors.main([
        "--kind", "concept", "--out", "Data/eastmoney_concepts.json",
        "--refresh", "--min-interval", "3",
    ])
    print("concept rc=", rc, flush=True)
    if rc != 0:
        return 1

    print("=== 7.2 industry ===", flush=True)
    rc = eastmoney_sectors.main([
        "--kind", "industry", "--out", "Data/eastmoney_industries.json",
        "--refresh", "--min-interval", "3",
    ])
    print("industry rc=", rc, flush=True)
    if rc != 0:
        return 1

    print("=== 7.3+7.4 BK0995 daily ===", flush=True)
    rc = eastmoney_kline.main([
        "--codes", "BK0995", "--klt", "101", "--beg", "20200101",
        "--db-path", "Data/kl_store.duckdb", "--min-interval", "3",
    ])
    print("kline rc=", rc, flush=True)
    if rc != 0:
        return 1

    print("=== 7.5 code map ===", flush=True)
    rc = check.main(["--report", "Data/sector_code_map_report.json"])
    print("7.5 rc=", rc, flush=True)

    print("=== 7.6 sector chan ===", flush=True)
    rc = compute_sector_structure.main(["--codes", "BK0995", "--kl-type", "K_DAY"])
    print("7.6 rc=", rc, flush=True)

    print("=== verify ===", flush=True)
    import duckdb
    import psycopg2

    con = duckdb.connect("Data/kl_store.duckdb", read_only=True)
    print("duckdb:", con.execute(
        "select code, kl_type, autype, source, count(*), min(time_key), max(time_key) "
        "from kline where code='bk.BK0995' group by all").fetchall())
    con.close()

    c = psycopg2.connect(host="127.0.0.1", port=5432, user="postgres",
                         password="postgres", dbname="chan")
    cur = c.cursor()
    cur.execute(
        "select sector_code,kl_type,trade_date,has_bsp,bsp_date,bsp_is_sure,"
        "last_zs_high,last_zs_low,price,structure_json->>'klines' "
        "from sector_structure where sector_code='BK0995'"
    )
    print("pg:", cur.fetchall())
    c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
