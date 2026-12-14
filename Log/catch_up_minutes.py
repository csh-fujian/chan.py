"""分钟级 catch_up 驱动（本机运维用，Log/ 下不提交）。

按级别循环调用 `WebAPI.incremental_engine.catch_up(periods=[level], limit=batch)`，
直到该级别无 stale 键或连续多轮零更新。幂等可重入：每轮水位前进，stale 集合自然缩小。
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from WebAPI.incremental_engine import catch_up, list_stale_keys  # noqa: E402

log = logging.getLogger("catch_up_driver")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--period", required=True, help="30m / 60m / 15m / 5m")
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--max-idle", type=int, default=2, help="连续零更新轮数上限")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(ROOT / "Log" / f"catch_up_{args.period}.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )

    remaining = len(list_stale_keys(periods=[args.period]))
    log.info("start period=%s stale=%d batch=%d", args.period, remaining, args.batch)
    idle = 0
    round_no = 0
    while True:
        round_no += 1
        t0 = time.time()
        try:
            res = catch_up(periods=[args.period], limit=args.batch)
        except Exception:
            log.exception("round %d failed entirely", round_no)
            return 1
        scanned = res.get("scanned", 0)
        updated = res.get("updated", 0)
        failed = len(res.get("failed") or [])
        log.info(
            "round %d scanned=%d updated=%d failed=%d elapsed=%.1fs",
            round_no, scanned, updated, failed, time.time() - t0,
        )
        if scanned == 0:
            log.info("no stale keys left, done")
            return 0
        if updated == 0:
            idle += 1
            if idle >= args.max_idle:
                log.info("idle %d rounds with zero update, stop", idle)
                return 0
        else:
            idle = 0


if __name__ == "__main__":
    sys.exit(main())
