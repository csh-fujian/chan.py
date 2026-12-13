# -*- coding: utf-8 -*-
"""因子与缠论结构分的共线检查（Phase 5 Task 5.3）。

Q5 §1 风险：因子与缠论结构可能高度共线（都是动量）。本脚本计算每个因子
与结构分（``bsp_index.grade_score`` 的每股最大值）的 Pearson 相关系数，
``|r| > --threshold``（默认 0.7）标记为共线；因子轴默认排除共线因子。

数据全部来自已落库的 ``factor_daily``（DuckDB，经 ``signals.kl_reader``）
与 PG ``bsp_index``，**不联网**。任一侧不可用 → 打印说明并以退出码 0 结束
（失败开放）。

用法::

    PG_DSN=<dsn> PYTHONPATH=. .venv/Scripts/python.exe \\
        Script/check_factor_collinearity.py --out 调研与需求分析/reports/phase5-因子共线.md
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_THRESHOLD = 0.7
MIN_SAMPLES = 5
PG_DOWN_TEXT = "PG/DuckDB 不可用，无法计算因子共线"


def pearson(xs, ys) -> float | None:
    """Pearson 相关系数；样本 < 3、缺失成对剔除、方差为 0 时返回 None。"""
    pairs = [
        (float(x), float(y))
        for x, y in zip(xs, ys)
        if x is not None and y is not None
    ]
    n = len(pairs)
    if n < 3:
        return None
    mean_x = sum(x for x, _ in pairs) / n
    mean_y = sum(y for _, y in pairs) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    var_x = sum((x - mean_x) ** 2 for x, _ in pairs)
    var_y = sum((y - mean_y) ** 2 for _, y in pairs)
    if var_x <= 0 or var_y <= 0:
        return None
    value = cov / math.sqrt(var_x * var_y)
    return max(-1.0, min(1.0, value))


def correlation_table(
    factor_values: dict[str, dict[str, float | None]],
    structure: dict[str, float],
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> list[dict]:
    """每个因子与结构分的相关性；``collinear`` 表示 ``|r| > threshold``。"""
    codes = sorted(
        code for code in structure if structure.get(code) is not None
    )
    rows: list[dict] = []
    for factor_id in sorted(factor_values):
        values = factor_values[factor_id]
        xs = [values.get(code) for code in codes]
        ys = [structure.get(code) for code in codes]
        pairs = sum(
            1 for x, y in zip(xs, ys) if x is not None and y is not None
        )
        r = pearson(xs, ys)
        rows.append(
            {
                "factor_id": factor_id,
                "samples": pairs,
                "r": None if r is None else round(r, 4),
                # 样本不足的相关系数不可靠，不得进入剔除清单。
                "collinear": bool(
                    r is not None
                    and pairs >= MIN_SAMPLES
                    and abs(r) > threshold
                ),
            }
        )
    return rows


def _connect():
    root = str(_REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)

    from WebAPI.config import PG_DSN

    if not PG_DSN:
        return None
    import psycopg2

    try:
        return psycopg2.connect(PG_DSN)
    except psycopg2.Error:
        return None


def load_structure_scores() -> dict[str, float]:
    """每股结构分（``bsp_index.grade_score`` 最大值）；PG 不可用返回 ``{}``。"""
    conn = _connect()
    if conn is None:
        return {}
    try:
        # 排除板块行（bk.*）：板块结构分不进个股共线检查。谓词唯一实现在
        # ChanAnalyse.DataAPI.sector_code，避免各处置字面量。
        # （_connect() 已把仓库根加入 sys.path，这里可直接 import。）
        from ChanAnalyse.DataAPI.sector_code import exclude_sectors_sql

        with conn.cursor() as cur:
            cur.execute(
                "SELECT code, MAX(grade_score) FROM bsp_index "
                f"WHERE grade_score IS NOT NULL AND {exclude_sectors_sql()} "
                "GROUP BY code"
            )
            rows = cur.fetchall()
    except Exception:
        return {}
    finally:
        conn.close()
    return {
        str(code): float(score)
        for code, score in rows
        if code is not None and score is not None
    }


def load_factor_values(
    trade_date: str, codes: list[str]
) -> dict[str, dict[str, float | None]]:
    """``{factor_id: {code: value}}``（经统一 reader，失败返回 ``{}``）。"""
    from WebAPI.signals import kl_reader

    factor_ids = kl_reader.factor_ids(trade_date)
    if not factor_ids or not codes:
        return {}
    snapshot = kl_reader.factor_snapshot(codes, factor_ids, trade_date)
    if not snapshot:
        return {}
    out: dict[str, dict[str, float | None]] = {}
    for code, values in snapshot.items():
        for factor_id, value in values.items():
            out.setdefault(factor_id, {})[code] = value
    return out


def render_markdown(
    rows: list[dict], trade_date: str, threshold: float
) -> str:
    lines = [
        "# 因子与缠论结构分共线检查",
        "",
        f"> 口径：``bsp_index.grade_score``（每股最大值）与 ``factor_daily`` "
        f"（{trade_date}）的 Pearson r；``|r| > {threshold:g}`` 标记为共线。",
        f"> 样本 < {MIN_SAMPLES} 的因子只报样本数，不给结论。",
        "",
        "| 因子 | 样本数 | r | 共线 |",
        "| --- | ---: | ---: | --- |",
    ]
    for row in rows:
        if row["samples"] < MIN_SAMPLES:
            lines.append(
                f"| {row['factor_id']} | {row['samples']} | 样本不足 | — |"
            )
        else:
            r_text = "—" if row["r"] is None else f"{row['r']:+.4f}"
            lines.append(
                f"| {row['factor_id']} | {row['samples']} | {r_text} | "
                f"{'是' if row['collinear'] else '否'} |"
            )
    return "\n".join(lines)


def collinear_payload(
    rows: list[dict], trade_date: str, threshold: float
) -> dict:
    """机器可读结果（``factor_ctx`` 的 ``FACTOR_COLLINEAR_FILE`` 消费）。"""
    return {
        "trade_date": trade_date,
        "threshold": threshold,
        "collinear": [
            row["factor_id"]
            for row in rows
            if row.get("collinear") and row.get("samples", 0) >= MIN_SAMPLES
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="因子与缠论结构分共线检查（只读）"
    )
    parser.add_argument("--date", default="", help="因子交易日；缺省取库内最新")
    parser.add_argument(
        "--threshold", type=float, default=DEFAULT_THRESHOLD
    )
    parser.add_argument("--out", default="", help="markdown 输出路径")
    parser.add_argument(
        "--json-out",
        default="",
        help="JSON 输出路径（collinear 数组供 FACTOR_COLLINEAR_FILE 消费）",
    )
    args = parser.parse_args(argv)

    from WebAPI.signals import kl_reader

    trade_date = str(args.date or "")[:10] or kl_reader.factor_latest_date()
    structure = load_structure_scores()
    if not trade_date or not structure:
        print(PG_DOWN_TEXT)
        return 0

    factor_values = load_factor_values(trade_date, sorted(structure))
    if not factor_values:
        print(PG_DOWN_TEXT)
        return 0

    rows = correlation_table(
        factor_values, structure, threshold=args.threshold
    )
    text = render_markdown(rows, trade_date, args.threshold)
    if args.out:
        path = Path(args.out)
        if not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"共线报告已写入 {path}（{len(rows)} 个因子）")
    else:
        print(text)

    if args.json_out:
        import json

        payload = collinear_payload(rows, trade_date, args.threshold)
        json_path = Path(args.json_out)
        if not json_path.parent.exists():
            json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            f"共线 JSON 已写入 {json_path}"
            f"（{len(payload['collinear'])} 个共线因子）"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
