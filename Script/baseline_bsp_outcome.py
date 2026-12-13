# -*- coding: utf-8 -*-
"""重建买卖点（BSP）T+N 真实回测基线（只读；Phase 5 Task 5.0 守门前置）。

基线口径与 ``WebAPI/signals/signal_store.py::outcome_summary`` 对齐：

- 数据源：``signal_event``（``kind='bsp'``）JOIN ``signal_outcome``
  （``horizon IN (1, 3, 5, 10)``），只统计 ``signal_outcome.status='ok'``；
- 主胜率（方向）：``direction_correct`` 为真的比例，分母只算
  ``direction_correct IS NOT NULL``（与 ``WebAPI/signals/outcome.py`` 的方向
  判定一致：买点涨、卖点跌才算方向正确）；
- 参考胜率（收益>0）：``return_pct > 0`` 的比例（沿用 ``outcome_summary`` 的
  表达式）。``bsp_index`` 同时含买点与卖点，直接用它会把「做空盈利」计为负，
  因此该列只作参考，**不是**守门口径；
- 平均收益 / 平均超额：``AVG(return_pct)`` / ``AVG(excess_pct)``；
- 止损命中率：``COUNT(*) FILTER (WHERE hit_stop)`` 除以
  ``COUNT(*) FILTER (WHERE hit_stop IS NOT NULL)``（未知不计入分母）。

与 ``outcome_summary`` 的差异是分组维度：本脚本按
``signal_event.grade_score`` 分档（80+ / 60-79 / 40-59 / 20-39 / 0-19 /
未评分）× ``bsp_index.is_sure``（已确认 / 未确认）×
``signal_event.direction``（买入 / 卖出）× ``horizon`` 分组。买卖点必须
拆开统计，不能把买点与卖点的胜率混在一个格子里。
``grade_score IS NULL`` 单独成档，**不并入** ``0-19``（同
``_GRADE_BUCKET_SQL`` 的语义）；未确认信号（``is_sure=false``）也**不排除**
（``Debug/bsp_perf_verify.py`` 的 ``if not is_sure: continue`` 不能当基线）。

样本数 < 30 的格子只报样本数，不给胜率/收益/止损结论。

用法::

    PG_DSN=<dsn> PYTHONPATH=. .venv/Scripts/python.exe \\
        Script/baseline_bsp_outcome.py --out 调研与需求分析/reports/phase5-基线.md

PG 不可用（未配置 DSN、连不上、或表缺失）时打印「PG 不可用，无法生成基线」
并以退出码 0 结束（失败开放）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

# 持有期与 ``signal_outcome`` 写入侧一致（WebAPI/signals/outcome.py::HORIZONS）。
HORIZONS = (1, 3, 5, 10)
# 低于该样本数的格子只报样本数，不给结论。
MIN_SAMPLES = 30

# 分档顺序即报告展示顺序；SQL CASE 与渲染共用这一份定义。
BUCKET_ORDER = ("80+", "60-79", "40-59", "20-39", "0-19", "未评分")
SURE_ORDER = ("已确认", "未确认")
UNKNOWN_SURE = "未知"
DIRECTION_ORDER = ("买入", "卖出")
UNKNOWN_DIRECTION = "其他"

PG_DOWN_TEXT = "PG 不可用，无法生成基线"

# 报告开头必须写明的来源，避免把 vp_entry 的 ALL 桶数字当成 bsp_index 基线。
SOURCE_DISCLAIMER = (
    "本基线来自 `signal_outcome`，与 `Debug/vp_entry` 的 41.67%/-0.82% 无关。"
)


def grade_bucket_case(col: str = "e.grade_score") -> str:
    """生成分档 CASE；``NULL`` 落到最后的「未评分」，不并入任何数值档。

    边界与 ``signal_store._GRADE_BUCKET_SQL`` 一致（80 / 60），并补齐
    40 / 20 / 0 三档。最后一个数值档用 ``IS NOT NULL`` 兜底，保证 NULL
    永远不会被算进 ``0-19``。
    """
    return (
        f"CASE WHEN {col} >= 80 THEN '80+' "
        f"WHEN {col} >= 60 THEN '60-79' "
        f"WHEN {col} >= 40 THEN '40-59' "
        f"WHEN {col} >= 20 THEN '20-39' "
        f"WHEN {col} IS NOT NULL THEN '0-19' "
        "ELSE '未评分' END"
    )


def _horizon_sql() -> str:
    """``IN (1, 3, 5, 10)``；HORIZONS 是模块常量整数，无注入面。"""
    return ", ".join(str(int(h)) for h in HORIZONS)


# 确认状态优先取 ``bsp_index.is_sure``（重算后的当前真值）；存量信号在
# bsp_index 中找不到对应行时，回退到写入时的快照 ``signal_event.payload``。
# 子查询按业务键聚合，避免同一买卖点因 autype 不同产生多行、放大样本数。
SUMMARY_SQL = f"""
SELECT {grade_bucket_case("e.grade_score")} AS grade_bucket,
       COALESCE(b.is_sure, (e.payload->>'is_sure')::boolean) AS is_sure,
       o.horizon AS horizon,
       e.direction AS direction,
       COUNT(*) AS samples,
       COUNT(*) FILTER (WHERE o.return_pct IS NOT NULL) AS with_return,
       COUNT(*) FILTER (WHERE o.direction_correct IS NOT NULL) AS dir_known,
       AVG(CASE WHEN o.direction_correct IS NULL THEN NULL
                WHEN o.direction_correct THEN 1.0
                ELSE 0.0 END) AS win_rate_dir,
       AVG(CASE WHEN o.return_pct IS NULL THEN NULL
                WHEN o.return_pct > 0 THEN 1.0
                ELSE 0.0 END) AS win_rate_ret,
       AVG(o.return_pct) AS avg_return_pct,
       AVG(o.excess_pct) AS avg_excess_pct,
       COUNT(*) FILTER (WHERE o.hit_stop) AS stop_hits,
       COUNT(*) FILTER (WHERE o.hit_stop IS NOT NULL) AS stop_known
  FROM signal_event e
  JOIN signal_outcome o
    ON o.signal_event_id = e.id
   AND o.horizon IN ({_horizon_sql()})
  LEFT JOIN (
        SELECT code, kl_type, bsp_type, time_key,
               bool_or(is_sure) AS is_sure
          FROM bsp_index
         GROUP BY code, kl_type, bsp_type, time_key
       ) b
    ON b.code = e.code
   AND b.kl_type = e.kl_type
   AND b.bsp_type = e.type
   AND b.time_key = e.time_key
 WHERE e.kind = 'bsp'
   AND o.status = 'ok'
 GROUP BY 1, 2, 3, 4
"""


def _round(value, digits: int = 4):
    return round(float(value), digits) if value is not None else None


def _connect():
    """返回 PG 连接；未配置 DSN 或连接失败返回 ``None``（失败开放）。"""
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


def fetch_rows(conn) -> list[tuple]:
    """执行聚合 SQL；返回 ``(bucket, is_sure, horizon, direction, ...)`` 行。"""
    with conn.cursor() as cur:
        cur.execute(SUMMARY_SQL)
        return list(cur.fetchall())


def sure_label(value) -> str:
    if value is True:
        return "已确认"
    if value is False:
        return "未确认"
    return UNKNOWN_SURE


def direction_label(value) -> str:
    """``signal_event.direction`` → 报告标签；未知值不丢弃，标为「其他」。"""
    text = str(value or "").strip().lower()
    if text == "buy":
        return "买入"
    if text == "sell":
        return "卖出"
    return UNKNOWN_DIRECTION


def build_cells(rows) -> list[dict]:
    """把 SQL 行转成报告用字典；列顺序与 :data:`SUMMARY_SQL` 的 SELECT 一致。"""
    cells: list[dict] = []
    for row in rows:
        (
            bucket,
            is_sure,
            horizon,
            direction,
            samples,
            with_return,
            dir_known,
            win_rate_dir,
            win_rate_ret,
            avg_return_pct,
            avg_excess_pct,
            stop_hits,
            stop_known,
        ) = row
        cells.append(
            {
                "bucket": str(bucket),
                "is_sure": is_sure,
                "horizon": int(horizon),
                "direction": str(direction or ""),
                "samples": int(samples),
                "with_return": int(with_return),
                "dir_known": int(dir_known),
                "win_rate_dir": _round(win_rate_dir),
                "win_rate_ret": _round(win_rate_ret),
                "avg_return_pct": _round(avg_return_pct),
                "avg_excess_pct": _round(avg_excess_pct),
                "stop_hits": int(stop_hits),
                "stop_known": int(stop_known),
            }
        )
    return cells


def _fmt_pct(value, *, scale: float = 1.0, signed: bool = False) -> str:
    if value is None:
        return "暂无"
    number = float(value) * scale
    sign = "+" if signed and number > 0 else ""
    return f"{sign}{number:.2f}%"


def _fmt_stop_rate(hits: int, known: int) -> str:
    if not known:
        return "—"
    return f"{hits / known * 100:.2f}%（已知 {known}）"


def _cell_line(
    bucket: str, label: str, direction: str, cell: dict | None
) -> str:
    if cell is None:
        return f"| {bucket} | {label} | {direction} | 0 | — | — | — | — | — |"
    samples = cell["samples"]
    if samples < MIN_SAMPLES:
        # 只报样本数，不给胜率/收益/止损结论。
        return (
            f"| {bucket} | {label} | {direction} | {samples} | "
            "样本不足 | — | — | — | — |"
        )
    return (
        f"| {bucket} | {label} | {direction} | {samples} | "
        f"{_fmt_pct(cell['win_rate_dir'], scale=100.0)} | "
        f"{_fmt_pct(cell['win_rate_ret'], scale=100.0)} | "
        f"{_fmt_pct(cell['avg_return_pct'], signed=True)} | "
        f"{_fmt_pct(cell['avg_excess_pct'], signed=True)} | "
        f"{_fmt_stop_rate(cell['stop_hits'], cell['stop_known'])} |"
    )


_HEADER = (
    "| 分档 | 确认 | 方向 | 样本数 | 胜率(方向) | "
    "胜率(收益>0)（仅参考） | 平均收益 | 平均超额 | 止损命中率 |"
)
_SEPARATOR = (
    "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"
)


def render_markdown(cells: list[dict]) -> str:
    """渲染完整基线报告（开头固定写明来源与 vp_entry 无关）。"""
    index = {
        (
            cell["bucket"],
            sure_label(cell["is_sure"]),
            direction_label(cell["direction"]),
            cell["horizon"],
        ): cell
        for cell in cells
    }
    sure_labels = list(SURE_ORDER)
    if any(sure_label(cell["is_sure"]) == UNKNOWN_SURE for cell in cells):
        sure_labels.append(UNKNOWN_SURE)
    direction_labels = list(DIRECTION_ORDER)
    if any(
        direction_label(cell["direction"]) == UNKNOWN_DIRECTION for cell in cells
    ):
        direction_labels.append(UNKNOWN_DIRECTION)

    lines = [
        "# 买卖点 T+N 真实回测基线（分数分档 × 是否确认 × 买卖方向）",
        "",
        f"> {SOURCE_DISCLAIMER}",
        ">",
        "> 数据来源：`signal_event`（`kind='bsp'`）JOIN `signal_outcome`"
        f"（`horizon IN ({_horizon_sql()})`，仅 `status='ok'`）。",
        "> 分档取 `signal_event.grade_score`（写入时来自 "
        "`bsp_index.grade_score` 的快照）；确认状态取 `bsp_index.is_sure`"
        "（缺失时回退 `signal_event.payload.is_sure`）；方向取 "
        "`signal_event.direction`。",
        "> 主胜率口径为 `direction_correct`（与 `WebAPI/signals/outcome.py` "
        "的方向判定一致）；`return_pct > 0` 仅作参考（多空混合口径）。",
        f"> 样本数 < {MIN_SAMPLES} 的格子只报样本数，不给结论。",
        "",
        "## 口径说明",
        "",
        "- 只统计 `signal_outcome.status='ok'`；一字板 `unfillable` 不参与。",
        "- 胜率(方向) = `AVG(CASE WHEN direction_correct IS NULL THEN NULL "
        "WHEN direction_correct THEN 1.0 ELSE 0.0 END)`；分母只算 "
        "`direction_correct IS NOT NULL`。买点涨、卖点跌才计为胜。",
        "- 胜率(收益>0) = `AVG(CASE WHEN return_pct IS NULL THEN NULL "
        "WHEN return_pct > 0 THEN 1.0 ELSE 0.0 END)`；多空混合口径，仅参考。",
        "- 平均收益 = `AVG(return_pct)`；平均超额 = `AVG(excess_pct)`。",
        "- 止损命中率 = `COUNT(*) FILTER (WHERE hit_stop)` / "
        "`COUNT(*) FILTER (WHERE hit_stop IS NOT NULL)`。",
        "- 分档边界：`>=80` / `>=60` / `>=40` / `>=20`，其余非空值归 `0-19`；"
        "`grade_score IS NULL` 单独为「未评分」，不并入 `0-19`。",
        "- 分档取 `signal_event.grade_score`（信号写入时的快照），**不取** "
        "`bsp_index` 当前值：后者会随重算漂移，基线应固定在当时可见的分数上；"
        "确认状态才取 `bsp_index.is_sure`（重算后的当前真值）。",
        "- 未确认信号（`is_sure=false`）单独成组并保留，不排除。",
        "- 买入点与卖出点按 `signal_event.direction` 分开统计，不混算胜率。",
        "",
    ]

    if not cells:
        lines.extend(
            [
                "## 结果",
                "",
                "`signal_outcome` 中暂无符合条件的买卖点样本"
                "（`kind='bsp'` 且 `status='ok'`）。",
                "",
            ]
        )
        return "\n".join(lines)

    for horizon in HORIZONS:
        lines.extend(
            [
                f"## T+{horizon}",
                "",
                _HEADER,
                _SEPARATOR,
            ]
        )
        for bucket in BUCKET_ORDER:
            for label in sure_labels:
                for direction in direction_labels:
                    lines.append(
                        _cell_line(
                            bucket,
                            label,
                            direction,
                            index.get((bucket, label, direction, horizon)),
                        )
                    )
        lines.extend(["", "> 胜率(收益>0) 为多空混合口径，仅参考。", ""])

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从 signal_outcome 重建买卖点 T+N 真实基线（只读）"
    )
    parser.add_argument(
        "--out",
        default="",
        help="markdown 输出路径；省略时打印到标准输出",
    )
    args = parser.parse_args(argv)

    conn = _connect()
    if conn is None:
        print(PG_DOWN_TEXT)
        return 0

    try:
        rows = fetch_rows(conn)
    except Exception as exc:  # noqa: BLE001 - 只读报告脚本，失败开放
        print(PG_DOWN_TEXT)
        print(f"（查询失败：{type(exc).__name__}: {exc}）", file=sys.stderr)
        return 0
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - 关闭失败不掩盖主结果
            pass

    text = render_markdown(build_cells(rows))
    if args.out:
        path = Path(args.out)
        if not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"基线已写入 {path}（{len(rows)} 个格子）")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
