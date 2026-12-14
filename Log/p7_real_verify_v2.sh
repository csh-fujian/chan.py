#!/usr/bin/env bash
# Phase 7 真机验证（v2）：低频等待东财恢复，成功后自动串跑 7.2–7.6。
# 关键改动：探测间隔 10 分钟、连续两次有效 JSON 才开工；采集用 8s 控频。
# 仅本地验证用，不提交（Log/ 下）。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
LOG=Log/p7_real_verify_v2.log
DSN="host=127.0.0.1 port=5432 user=postgres password=postgres dbname=chan"
PY=.venv/Scripts/python.exe

# 有效响应：JSON 且 data.total 是 > 100 的整数（HTML/空响应一律不算）。
probe() {
  curl -4 -s --max-time 10 \
    "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=1&po=1&np=1&fltt=2&invt=2&fid=f12&fs=m:90+t:3&fields=f12,f14" \
  | "$PY" -c 'import json,sys
try:
    d=json.load(sys.stdin)
    sys.exit(0 if isinstance(d.get("data"),dict) and int(d["data"].get("total") or 0) > 100 else 1)
except Exception:
    sys.exit(1)'
}

list_count() {
  "$PY" -c 'import json,sys
try:
    d=json.load(open(sys.argv[1],encoding="utf-8"))
    print(len(d.get("sectors") or []))
except Exception:
    print(0)' "$1"
}

echo "=== Phase 7 real verify v2 start $(date '+%F %T') ===" > "$LOG"
ok=0
for r in $(seq 1 18); do
  sleep 600
  if ! probe; then
    echo "round $r: blocked at $(date '+%T')" >> "$LOG"
    continue
  fi
  echo "round $r: probe OK at $(date '+%T')，等待 10s 复核" >> "$LOG"
  sleep 10
  if ! probe; then
    echo "round $r: 复核失败（偶发窗口），继续等待" >> "$LOG"
    continue
  fi

  echo "--- 7.2 concept list ---" >> "$LOG"
  PYTHONPATH=. "$PY" Data/eastmoney_sectors.py --kind concept \
    --out Data/eastmoney_concepts.json --refresh --min-interval 8 >> "$LOG" 2>&1
  c=$(list_count Data/eastmoney_concepts.json)
  echo "concept count=$c" >> "$LOG"
  if [ "$c" -lt 100 ]; then echo "round $r: concept 不足，重试" >> "$LOG"; continue; fi

  echo "--- 7.2 industry list ---" >> "$LOG"
  PYTHONPATH=. "$PY" Data/eastmoney_sectors.py --kind industry \
    --out Data/eastmoney_industries.json --refresh --min-interval 8 >> "$LOG" 2>&1
  ic=$(list_count Data/eastmoney_industries.json)
  echo "industry count=$ic" >> "$LOG"
  if [ "$ic" -lt 50 ]; then echo "round $r: industry 不足，重试" >> "$LOG"; continue; fi

  echo "--- 7.3+7.4 BK0995 daily fetch + ingest ---" >> "$LOG"
  PYTHONPATH=. "$PY" Data/eastmoney_kline.py --codes BK0995 --klt 101 \
    --beg 20200101 --db-path Data/kl_store.duckdb --min-interval 8 >> "$LOG" 2>&1
  echo "kline exit=$?" >> "$LOG"

  echo "--- 7.5 code map check ---" >> "$LOG"
  PYTHONPATH=. "$PY" Script/check_sector_code_map.py \
    --report Data/sector_code_map_report.json >> "$LOG" 2>&1
  echo "7.5 exit=$?" >> "$LOG"

  echo "--- 7.6 sector chan (real PG chan.public) ---" >> "$LOG"
  PG_DSN="$DSN" PYTHONPATH=. "$PY" Data/compute_sector_structure.py \
    --codes BK0995 --kl-type K_DAY >> "$LOG" 2>&1
  echo "7.6 exit=$?" >> "$LOG"

  echo "--- verify DuckDB + PG ---" >> "$LOG"
  PG_DSN="$DSN" PYTHONPATH=. "$PY" - >> "$LOG" 2>&1 <<'PY'
import duckdb, psycopg2
con = duckdb.connect("Data/kl_store.duckdb", read_only=True)
rows = con.execute(
    "select code, kl_type, autype, source, count(*), min(time_key), max(time_key) "
    "from kline where code='bk.BK0995' group by all").fetchall()
print("duckdb:", rows)
con.close()
c = psycopg2.connect(host="127.0.0.1", port=5432, user="postgres",
                     password="postgres", dbname="chan")
cur = c.cursor()
cur.execute("select sector_code,kl_type,trade_date,has_bsp,bsp_date,bsp_is_sure,"
            "last_zs_high,last_zs_low,price,structure_json->>'klines' "
            "from sector_structure where sector_code='BK0995'")
print("pg:", cur.fetchall())
c.close()
PY
  echo "=== done $(date '+%F %T') ===" >> "$LOG"
  ok=1
  break
done
if [ "$ok" -eq 0 ]; then
  echo "GAVE UP $(date '+%F %T')" >> "$LOG"
  exit 1
fi
