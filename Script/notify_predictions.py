# -*- coding: utf-8 -*-
"""手动推送预测判定（Phase 3 B2：``sector_flow`` 不自动群发时的入口）。

默认只支持 ``--kind sector_flow``：读当日台账，按 ``|net_inflow|`` 取前
``--limit`` 个板块推送（走 ``route_store`` 已注册的
``prediction.sector_flow`` 路由与同一套去重/免责文案）。

用法::

    PG_DSN=... PYTHONPATH=. .venv/Scripts/python.exe \
        Script/notify_predictions.py --date 2026-12-11 --limit 5

未配置 PG / 当日无判定 / 渠道未配置时打印统计并以退出码 0 结束（失败开放）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from WebAPI.predictions import notify  # noqa: E402

MANUAL_KINDS = ("sector_flow",)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="手动推送预测判定（只读台账 + 通知）")
    parser.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    parser.add_argument("--kind", default="sector_flow", choices=MANUAL_KINDS)
    parser.add_argument("--limit", type=int, default=5, help="最多推送几条（按净流入绝对值）")
    args = parser.parse_args(argv)

    result = notify.notify_kind(args.date[:10], args.kind, limit=args.limit)
    print(f"{args.kind} {args.date}: sent={result['sent']} skipped={result['skipped']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
