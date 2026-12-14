#!/usr/bin/env bash
# Phase 7 真机验证：等东财解封后，一次跑完 7.2/7.3/7.4/7.5/7.6。
# 仅本地验证用，不提交（Log/ 下）。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
LOG=Log/p7_real_verify.log
DSN="host=127.0.0.1 port=5432 user=postgres password=postgres dbname=chan"
PY=.venv/Scripts/python.exe

probe() {
  local resp
  resp=$(curl -4 -s --max-time 8 "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=1&po=1&np=1&fltt=2&invt=2&fid=f12&fs=m:90+t:3&fields=f12,f14")
  printf '%s' "$resp" | grep -q '"total"'
}

echo "=== Phase 7 real verify start $(date '+%F %T') ===" > "$LOG"
for i in $(seq 1 120); do
  if probe; then
    echo "recovered at $(date '+%T') attempt $i" >> "$LOG"
    break
  fi
  echo "blocked attempt $i at $(date '+%T')" >> "$LOG"
  sleep 60
done
if ! probe; then
  echo "GAVE UP after 120 attempts $(date '+%F %T')" >> "$LOG"
  exit 1
fi

echo "--- 7.2 concept list ---" >> "$LOG"
PYTHONPATH=. "$PY" Data/eastmoney_sectors.py --kind concept \
  --out Data/eastmoney_concepts.json --refresh >> "$LOG" 2>&1
sleep 5
echo "--- 7.2 industry list ---" >> "$LOG"
PYTHONPATH=. "$PY" Data/eastmoney_sectors.py --kind industry \
  --out Data/eastmoney_industries.json --refresh >> "$LOG" 2>&1
sleep 5

echo "--- 7.3+7.4 BK0995 daily fetch + ingest ---" >> "$LOG"
PYTHONPATH=. "$PY" Data/eastmoney_kline.py --codes BK0995 --klt 101 \
  --beg 20200101 --db-path Data/kl_store.duckdb >> "$LOG" 2>&1
echo "kline exit=$?" >> "$LOG"
sleep 3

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
print("duckdb:", con.execute(
    "select code, kl_type, autype, source, count(*), min(time_key), max(time_key) "
    "from kline where code='bk.BK0995' group by all").fetchall())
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
