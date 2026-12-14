"""Phase 1 分钟线补灌驱动（本机运维用，Log/ 下不提交）。

每批 20 只 × 4 级别（配置继承 Data/ingest_config.pool200_minute.json 的
begin=20230101 / autype=NONE），从库内缺失集合动态取批，直到补齐或批次失败。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = ROOT / "Data" / "ingest_config.pool200_minute.json"
TMP = ROOT / "Log" / "ingest_minute_batch_next.json"
LOG = ROOT / "Log" / "backfill_minutes.log"
PY = ROOT / ".venv" / "Scripts" / "python.exe"
BATCH = 20
MAX_ROUNDS = 9
LEVELS = ("K_5M", "K_15M", "K_30M", "K_60M")


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def licence() -> str:
    first = (ROOT / "文件夹记录" / "lisence.md").read_text(encoding="utf-8").splitlines()[0]
    return first.split("：", 1)[-1].split(":", 1)[-1].strip()


def missing_codes() -> list[dict]:
    import duckdb

    cfg = json.loads(CFG.read_text(encoding="utf-8"))
    conn = duckdb.connect(cfg["db_path"], read_only=True)
    try:
        rows = conn.execute(
            "select distinct code from kline where kl_type in (?,?,?,?) and autype='NONE'",
            list(LEVELS),
        ).fetchall()
    finally:
        conn.close()
    have = {r[0] for r in rows}
    return [s for s in cfg["stocks"] if s["code"] not in have]


def main() -> int:
    env = dict(os.environ, PYTHONPATH=str(ROOT), MAIRUI_LICENCE=licence())
    for rnd in range(1, MAX_ROUNDS + 1):
        missing = missing_codes()
        log(f"round {rnd}: missing={len(missing)}")
        if not missing:
            log("all covered, done")
            return 0
        batch = missing[:BATCH]
        cfg = json.loads(CFG.read_text(encoding="utf-8"))
        cfg["stocks"] = batch
        TMP.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"round {rnd}: run {len(batch)} codes -> {batch[0]['code']}..{batch[-1]['code']}")
        proc = subprocess.run(
            [str(PY), "Data/download_kl.py", "--config", str(TMP)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=3600,
        )
        tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-3:]
        for line in tail:
            log("  " + line)
        if proc.returncode != 0:
            log(f"round {rnd}: FAILED rc={proc.returncode}, stop")
            return proc.returncode
    log("max rounds reached, stop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
