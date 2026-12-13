# -*- coding: utf-8 -*-
"""买卖点上下文轴的回归守门（Phase 5 Task 5.6）。

判据（三条同时满足才算 **通过**）：

1. **样本量**：T+10 的高分组与低分组样本数都 ≥ 30；
2. **胜率提升**：T+10 与 T+5 的方向胜率提升都 ≥ 5 个百分点，且 T+10 平均
   超额提升 ≥ 1 个百分点（由负转正也算）；
3. **非分数膨胀**：胜率没有差异（< 5pp）→ 判不通过——加轴后分数整体上移
   但胜率不变正是要防的情况。

样本不足 → **无法判定**（不把「没结论」当「通过」）。分组口径：

- ``high``：``bsp_index.context_score >= --threshold``（默认 15 / 30）；
- ``low``：非空但低于阈值；
- ``null``：未评估（存量行/三轴缺失）。

胜率口径与 Task 5.0 基线一致：``direction_correct`` 为主，``excess_pct`` 为
平均超额；买/卖方向分开统计，守门看买点（选股/买点增强的主场景），卖点
同表列出作对照。

用法::

    PG_DSN=<dsn> PYTHONPATH=. .venv/Scripts/python.exe \\
        Script/gate_bsp_context.py --out 调研与需求分析/reports/phase5-守门报告.md
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

HORIZONS = (5, 10)
MIN_SAMPLES = 30
WIN_GAIN_PP = 0.05
EXCESS_GAIN_PP = 1.0  # 平均超额以百分点存储（1.69 = +1.69%）
DEFAULT_THRESHOLD = 15
GATE_DIRECTION = "buy"
PG_DOWN_TEXT = "PG 不可用，无法执行守门"

_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def table_name(value: str) -> str:
    """校验表名（仅标识符），防止 --table 注入。"""
    name = str(value or "").strip()
    if not _TABLE_RE.match(name):
        raise ValueError(f"非法表名: {value!r}")
    return name


SUMMARY_SQL = """
WITH ctx AS (
    SELECT code, kl_type, bsp_type, time_key,
           MAX(context_score) AS context_score
      FROM {table}
     GROUP BY code, kl_type, bsp_type, time_key
)
SELECT CASE WHEN c.context_score IS NULL THEN 'null'
            WHEN c.context_score >= %s THEN 'high'
            ELSE 'low' END AS grp,
       o.horizon AS horizon,
       e.direction AS direction,
       COUNT(*) AS samples,
       COUNT(*) FILTER (WHERE o.direction_correct IS NOT NULL) AS dir_known,
       AVG(CASE WHEN o.direction_correct IS NULL THEN NULL
                WHEN o.direction_correct THEN 1.0
                ELSE 0.0 END) AS win_rate_dir,
       AVG(o.excess_pct) AS avg_excess_pct
  FROM signal_event e
  JOIN signal_outcome o
    ON o.signal_event_id = e.id
   AND o.horizon IN (5, 10)
  LEFT JOIN ctx c
    ON c.code = e.code
   AND c.kl_type = e.kl_type
   AND c.bsp_type = e.type
   AND c.time_key = e.time_key
 WHERE e.kind = 'bsp'
   AND o.status = 'ok'
 GROUP BY 1, 2, 3
"""

GRP_ORDER = ("high", "low", "null")
GRP_LABELS = {"high": "高分组", "low": "低分组", "null": "未评估"}
DIRECTION_LABELS = {"buy": "买入", "sell": "卖出", "": "其他"}


def _direction_label(value: str) -> str:
    text = str(value or "").strip().lower()
    return DIRECTION_LABELS.get(text, "其他")


def fetch_cells(
    conn, threshold: float, table: str = "bsp_index"
) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            SUMMARY_SQL.format(table=table_name(table)), (threshold,)
        )
        rows = list(cur.fetchall())
    cells: list[dict] = []
    for grp, horizon, direction, samples, dir_known, win, excess in rows:
        cells.append(
            {
                "group": str(grp),
                "horizon": int(horizon),
                "direction": str(direction or ""),
                "samples": int(samples),
                "dir_known": int(dir_known),
                "win_rate_dir": None if win is None else round(float(win), 4),
                "avg_excess_pct": (
                    None if excess is None else round(float(excess), 4)
                ),
            }
        )
    return cells


def _index(cells: list[dict]) -> dict[tuple[str, int, str], dict]:
    return {
        (cell["group"], cell["horizon"], cell["direction"]): cell
        for cell in cells
    }


def _samples(cell: dict | None) -> int:
    return int(cell.get("samples") or 0) if cell else 0


def _dir_known(cell: dict | None) -> int:
    return int(cell.get("dir_known") or 0) if cell else 0


def _gain(high: dict | None, low: dict | None, key: str) -> float | None:
    if not high or not low:
        return None
    high_value = high.get(key)
    low_value = low.get(key)
    if high_value is None or low_value is None:
        return None
    return float(high_value) - float(low_value)


def evaluate_gate(
    cells: list[dict],
    *,
    min_samples: int = MIN_SAMPLES,
    direction: str = GATE_DIRECTION,
) -> dict:
    """三判据守门；返回 ``{verdict, reasons}``（pass/fail/undetermined）。"""
    index = _index(cells)
    reasons: list[str] = []

    high10 = index.get(("high", 10, direction))
    low10 = index.get(("low", 10, direction))
    high5 = index.get(("high", 5, direction))
    low5 = index.get(("low", 5, direction))

    if _samples(high10) < min_samples or _samples(low10) < min_samples:
        reasons.append(
            f"T+10 高/低分组样本不足：high={_samples(high10)}、"
            f"low={_samples(low10)}（要求各 ≥{min_samples}）"
        )
        return {"verdict": "undetermined", "reasons": reasons}
    if _dir_known(high10) < min_samples or _dir_known(low10) < min_samples:
        reasons.append(
            f"T+10 方向已知样本不足：high={_dir_known(high10)}、"
            f"low={_dir_known(low10)}（要求各 ≥{min_samples}）"
        )
        return {"verdict": "undetermined", "reasons": reasons}
    if _samples(high5) < min_samples or _samples(low5) < min_samples:
        reasons.append(
            f"T+5 高/低分组样本不足：high={_samples(high5)}、"
            f"low={_samples(low5)}（要求各 ≥{min_samples}）"
        )
        return {"verdict": "undetermined", "reasons": reasons}
    if _dir_known(high5) < min_samples or _dir_known(low5) < min_samples:
        reasons.append(
            f"T+5 方向已知样本不足：high={_dir_known(high5)}、"
            f"low={_dir_known(low5)}（要求各 ≥{min_samples}）"
        )
        return {"verdict": "undetermined", "reasons": reasons}

    win_gain10 = _gain(high10, low10, "win_rate_dir")
    win_gain5 = _gain(high5, low5, "win_rate_dir")
    excess_gain10 = _gain(high10, low10, "avg_excess_pct")
    if win_gain10 is None or win_gain5 is None:
        reasons.append("胜率无法计算（direction_correct 全缺失）")
        return {"verdict": "undetermined", "reasons": reasons}

    reasons.append(f"T+10 方向胜率提升 {win_gain10 * 100:+.2f}pp")
    reasons.append(f"T+5 方向胜率提升 {win_gain5 * 100:+.2f}pp")
    if excess_gain10 is not None:
        reasons.append(f"T+10 平均超额提升 {excess_gain10:+.2f}pp")

    if win_gain10 < WIN_GAIN_PP or win_gain5 < WIN_GAIN_PP:
        reasons.append(
            f"胜率提升未达 {WIN_GAIN_PP * 100:.0f}pp：疑似分数膨胀"
            "（分布上移但胜率不变），判不通过"
        )
        return {"verdict": "fail", "reasons": reasons}
    if excess_gain10 is None or excess_gain10 < EXCESS_GAIN_PP:
        reasons.append(
            f"平均超额提升未达 {EXCESS_GAIN_PP:.0f}pp，判不通过"
        )
        return {"verdict": "fail", "reasons": reasons}

    reasons.append("三判据全部满足：通过")
    return {"verdict": "pass", "reasons": reasons}


def _fmt_excess(value) -> str:
    """平均超额在库里已是百分点（1.69 = +1.69%），不再乘 100。"""
    return "—" if value is None else f"{float(value):+.2f}pp"


def _fmt_rate(value) -> str:
    return "—" if value is None else f"{float(value) * 100:.2f}%"


def render_markdown(
    cells: list[dict],
    verdict: dict,
    *,
    baseline_text: str = "",
    threshold: float = DEFAULT_THRESHOLD,
    table: str = "bsp_index",
    min_samples: int = MIN_SAMPLES,
) -> str:
    index = _index(cells)
    verdict_label = {
        "pass": "通过",
        "fail": "不通过",
        "undetermined": "无法判定",
    }.get(verdict.get("verdict"), "无法判定")

    lines = [
        "# Phase 5 买卖点上下文轴守门报告",
        "",
        f"> 数据表：`{table}`；分组阈值：`context_score >= {threshold:g}` "
        "为高分组；`NULL` 为未评估。",
        f"> 守门方向：{_direction_label(GATE_DIRECTION)}（卖点同表对照）。",
        f"> 判据：T+10/T+5 胜率提升 ≥ {WIN_GAIN_PP * 100:.0f}pp，"
        f"T+10 平均超额提升 ≥ {EXCESS_GAIN_PP:.0f}pp，"
        f"且高/低组样本各 ≥ {min_samples}。",
        "",
        f"## 结论：{verdict_label}",
        "",
    ]
    for reason in verdict.get("reasons") or []:
        lines.append(f"- {reason}")
    lines.append("")

    for horizon in HORIZONS:
        lines.extend(
            [
                f"## T+{horizon}",
                "",
                "| 分组 | 方向 | 样本数 | 方向已知 | 胜率(方向) | 平均超额 |",
                "| --- | --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for direction in ("buy", "sell"):
            for group in GRP_ORDER:
                cell = index.get((group, horizon, direction))
                lines.append(
                    f"| {GRP_LABELS[group]} | {_direction_label(direction)} | "
                    f"{_samples(cell)} | {_dir_known(cell)} | "
                    f"{_fmt_rate(cell.get('win_rate_dir') if cell else None)} | "
                    f"{_fmt_excess(cell.get('avg_excess_pct') if cell else None)} |"
                )
        lines.append("")

    lines.extend(
        [
            "## 基线（Task 5.0）",
            "",
            "> 守门必须同时给出基线，避免只看加轴后。",
            "",
        ]
    )
    if baseline_text.strip():
        lines.append(baseline_text.strip())
    else:
        lines.append("（未找到 `reports/phase5-基线.md`；请先跑 5.0 基线脚本。）")
    lines.append("")
    return "\n".join(lines)


def _connect():
    root = str(_REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)

    from WebAPI.config import PG_DSN

    if not PG_DSN:
        return None
    import psycopg2

    try:
        conn = psycopg2.connect(PG_DSN)
    except psycopg2.Error:
        return None
    conn.autocommit = True
    return conn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="买卖点上下文轴回测守门（只读）"
    )
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument(
        "--min-samples",
        type=int,
        default=MIN_SAMPLES,
        help="每组最小样本（正式守门 30；功能验证可临时调低）",
    )
    parser.add_argument("--out", default="", help="markdown 输出路径")
    parser.add_argument(
        "--table",
        default="bsp_index",
        help="目标表（默认 bsp_index；验证时可指向 bsp_index_verify 副本）",
    )
    parser.add_argument(
        "--baseline",
        default=str(
            _REPO_ROOT / "调研与需求分析" / "reports" / "phase5-基线.md"
        ),
        help="Task 5.0 基线报告路径（嵌入守门报告）",
    )
    args = parser.parse_args(argv)

    conn = _connect()
    if conn is None:
        print(PG_DOWN_TEXT)
        return 0
    try:
        cells = fetch_cells(conn, args.threshold, args.table)
    except Exception as exc:  # noqa: BLE001 - 只读报告失败开放
        print(PG_DOWN_TEXT)
        print(f"（查询失败：{type(exc).__name__}: {exc}）", file=sys.stderr)
        return 0
    finally:
        conn.close()

    verdict = evaluate_gate(cells, min_samples=max(1, args.min_samples))
    baseline_text = ""
    path = Path(args.baseline)
    if path.exists():
        baseline_text = path.read_text(encoding="utf-8")

    text = render_markdown(
        cells,
        verdict,
        baseline_text=baseline_text,
        threshold=args.threshold,
        table=table_name(args.table),
        min_samples=max(1, args.min_samples),
    )
    if args.out:
        out = Path(args.out)
        if not out.parent.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"守门报告已写入 {out}（结论：{verdict['verdict']}）")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
