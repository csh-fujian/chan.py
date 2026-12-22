# -*- coding: utf-8 -*-
"""
全级别 K 线加载完成后高分买点企微推送（含「介」整行加粗）。

筛选口径（仅买点 ``is_buy=True``、当日 ``bsp_date == target_date``、排除 ST/退市股）：
- 月线（``M``）：``grade_score >= 60``
- 周线（``W``）：``grade_score >= 60``
- 日线（``D``）：``grade_score >= 60``
- 60分钟（``60m``）：``grade_score > 65``（整型即 ``>= 66``）
- 30分钟（``30m``）：``grade_score > 65``（整型即 ``>= 66``）

展示：按级别分组，同级别内含「介」（``entry_point=True``）优先排前并整行 ``**...**``
加粗展示；超长按 UTF-8 字节上限分片，避免触碰企微 4096 字节截断上限。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ... import bsp_store
from ...disclaimer import DISCLAIMER
from ...notify import notifier

log = logging.getLogger("wecom.pusher.eod_bsp_digest")

_BEIJING_TZ = timezone(timedelta(hours=8))

EOD_BSP_PUSH_ENABLED = os.environ.get("EOD_BSP_PUSH_ENABLED", "1").strip().lower() not in (
    "0",
    "false",
    "off",
    "no",
)

# (kl_type, 中文名, 整型最低分阈值, 文案描述)
LEVEL_RULES: tuple[tuple[str, str, int, str], ...] = (
    ("M", "月线", 60, "≥60分"),
    ("W", "周线", 60, "≥60分"),
    ("D", "日线", 60, "≥60分"),
    ("60m", "60分钟", 66, ">65分"),
    ("30m", "30分钟", 66, ">65分"),
)
TARGET_PERIODS: tuple[str, ...] = tuple(r[0] for r in LEVEL_RULES)

_MAX_CHUNK_BYTES = 3500
_PAGE_SIZE = 200
_MAX_PAGES = 50

_BSP_BUY_LABELS: dict[str, str] = {
    "1": "1B",
    "1p": "PZ-B",
    "2": "2B",
    "2s": "L2B",
    "2p": "L2B",
    "3": "3B",
    "3a": "3B(后)",
    "3b": "3B(内)",
}
_ENTRY_METHOD_LABELS: dict[str, str] = {
    "qjt": "区间套",
    "aux": "辅助确认",
}


def _today_bj() -> str:
    return datetime.now(_BEIJING_TZ).strftime("%Y-%m-%d")


def _extract_hhmm(kl_type: str, item: dict[str, Any]) -> str:
    if kl_type not in ("60m", "30m"):
        return ""
    tk = str(item.get("time_key") or "").strip()
    if len(tk) >= 16 and " " in tk:
        hhmm = tk[11:16]
        if hhmm != "00:00":
            return hhmm
    return ""


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def collect_eod_buy_signals(target_date: str) -> dict[str, list[dict[str, Any]]]:
    """按 5 个级别阈值从 ``bsp_index`` 拉取当日全部达标买点并去重排序。"""
    day = str(target_date)[:10]
    grouped: dict[str, list[dict[str, Any]]] = {}

    for kl_type, _label, min_score, _rule_desc in LEVEL_RULES:
        dedup: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for page in range(1, _MAX_PAGES + 1):
            res = bsp_store.query_bsp(
                kl_type=kl_type,
                date_from=day,
                date_to=day,
                is_buy=True,
                grade_score_min=min_score,
                sort_specs=[("grade_score", "desc"), ("bsp_time", "desc")],
                page=page,
                page_size=_PAGE_SIZE,
            )
            items = (res or {}).get("items") or []
            if not items:
                break
            for it in items:
                if it.get("is_buy") is not True:
                    continue
                score = it.get("grade_score")
                if score is None:
                    continue
                try:
                    score_int = int(score)
                except (TypeError, ValueError):
                    continue
                if score_int < min_score:
                    continue
                item_kl = str(it.get("kl_type") or kl_type).strip()
                if item_kl != kl_type:
                    continue
                key = (
                    kl_type,
                    str(it.get("code") or ""),
                    str(it.get("time_key") or it.get("bsp_date") or ""),
                    str(it.get("bsp_type") or ""),
                )
                prev = dedup.get(key)
                if prev is None or score_int > int(prev.get("grade_score") or 0):
                    row = dict(it)
                    row["kl_type"] = kl_type
                    row["grade_score"] = score_int
                    dedup[key] = row
            total = int((res or {}).get("total") or 0)
            if len(items) < _PAGE_SIZE or (total and page * _PAGE_SIZE >= total):
                break

        rows = list(dedup.values())
        # 同级别内：有「介」优先排前，其次高分优先，再按时间倒序、代码升序
        rows.sort(
            key=lambda r: (
                not bool(r.get("entry_point")),
                -int(r.get("grade_score") or 0),
            )
        )
        # 二次稳定排序：先按 code 升序、time_key 降序，再按 (not entry_point, -score)
        rows.sort(key=lambda r: str(r.get("code") or ""))
        rows.sort(key=lambda r: str(r.get("time_key") or r.get("bsp_date") or ""), reverse=True)
        rows.sort(
            key=lambda r: (
                not bool(r.get("entry_point")),
                -int(r.get("grade_score") or 0),
            )
        )
        grouped[kl_type] = rows

    return grouped


def _format_signal_line(kl_type: str, item: dict[str, Any]) -> str:
    code = str(item.get("code") or "").strip()
    name = str(item.get("name") or code).strip()
    raw_type = str(item.get("bsp_type") or "").strip()
    type_label = _BSP_BUY_LABELS.get(raw_type, f"{raw_type}B" if raw_type else "B")
    score = int(item.get("grade_score") or 0)

    price = item.get("price")
    price_seg = ""
    if price is not None:
        try:
            price_seg = f"｜{float(price):.2f}"
        except (TypeError, ValueError):
            price_seg = ""

    hhmm = _extract_hhmm(kl_type, item)
    time_seg = f"｜{hhmm}" if hhmm else ""
    sure = "已确认" if item.get("is_sure") else "未确认"

    if bool(item.get("entry_point")):
        method = _ENTRY_METHOD_LABELS.get(str(item.get("entry_method") or "").strip())
        tag = f"{type_label}·介({method})" if method else f"{type_label}·介"
        return f"**• {code} {name} {tag}｜{score}分{price_seg}{time_seg}｜{sure}**"
    return f"• {code} {name} {type_label}｜{score}分{price_seg}{time_seg}｜{sure}"


def _build_chunk_title(target_date: str, idx: int, total_chunks: int) -> str:
    if total_chunks <= 1:
        return f"📊 全级别买点汇总（{target_date}）"
    return f"📊 全级别买点汇总（{target_date} · {idx}/{total_chunks}）"


def render_eod_buy_digest(
    target_date: str,
    grouped: dict[str, list[dict[str, Any]]],
    *,
    max_chunk_bytes: int = _MAX_CHUNK_BYTES,
) -> list[dict[str, str]]:
    """渲染 Markdown 分片列表 ``[{"title": ..., "body": ...}, ...]``。"""
    counts = {kt: len(grouped.get(kt) or []) for kt, _, _, _ in LEVEL_RULES}
    total = sum(counts.values())
    if total == 0:
        return []

    entry_count = sum(
        1
        for kt, _, _, _ in LEVEL_RULES
        for it in (grouped.get(kt) or [])
        if bool(it.get("entry_point"))
    )
    nonzero_parts = [
        f"{label} {counts[kt]}"
        for kt, label, _, _ in LEVEL_RULES
        if counts[kt] > 0
    ]
    summary_block = (
        f"共命中 {total} 条（含 **介 {entry_count} 条**）：{' / '.join(nonzero_parts)}\n"
        "筛选口径：月/周/日买点 ≥60分，60m/30m买点 >65分；**加粗项含「介」**"
    )

    # 预留分片标题与编号的安全字节预算
    title_reserve = _utf8_len(_build_chunk_title(target_date, 99, 99)) + 2
    body_budget = max(256, max_chunk_bytes - title_reserve)
    disclaimer_line = f"\n\n{DISCLAIMER}"
    disclaimer_bytes = _utf8_len(disclaimer_line)

    raw_bodies: list[str] = []
    cur_lines: list[str] = [summary_block]
    cur_bytes = _utf8_len(summary_block)

    def _flush() -> None:
        nonlocal cur_lines, cur_bytes
        if cur_lines:
            raw_bodies.append("\n".join(cur_lines))
            cur_lines = []
            cur_bytes = 0

    for kt, label, _min_score, rule_desc in LEVEL_RULES:
        rows = grouped.get(kt) or []
        if not rows:
            continue
        header = f"### {label}（{rule_desc} · {len(rows)}条）"
        cont_header = f"### {label}（{rule_desc}，续）"
        first_line = _format_signal_line(kt, rows[0])

        prefix_gap = 2 if cur_lines else 0
        needed_start = prefix_gap + _utf8_len(header) + 1 + _utf8_len(first_line)
        if cur_lines and cur_bytes + needed_start > body_budget:
            _flush()
            prefix_gap = 0

        if prefix_gap:
            cur_lines.append("")
            cur_bytes += 1
        cur_lines.append(header)
        cur_bytes += _utf8_len(header) + (1 if prefix_gap else 0)

        for idx_row, item in enumerate(rows):
            line = _format_signal_line(kt, item)
            add_bytes = 1 + _utf8_len(line)
            # 如果当前不是该级别第一条且塞不下，切新片并补「续」标题
            if idx_row > 0 and cur_bytes + add_bytes > body_budget:
                _flush()
                cur_lines.append(cont_header)
                cur_bytes = _utf8_len(cont_header)
            cur_lines.append(line)
            cur_bytes += 1 + _utf8_len(line) if len(cur_lines) > 1 else _utf8_len(line)

    _flush()

    if not raw_bodies:
        return []

    if _utf8_len(raw_bodies[-1]) + disclaimer_bytes <= body_budget:
        raw_bodies[-1] = raw_bodies[-1] + disclaimer_line
    else:
        raw_bodies.append(DISCLAIMER)

    total_chunks = len(raw_bodies)
    chunks: list[dict[str, str]] = []
    for idx, body in enumerate(raw_bodies, 1):
        title = _build_chunk_title(target_date, idx, total_chunks)
        # 最终字节数兜底核验
        full_text = f"{title}\n\n{body}"
        if _utf8_len(full_text) > max_chunk_bytes:
            allowed_body = max_chunk_bytes - _utf8_len(title) - 2
            body = body.encode("utf-8")[: max(0, allowed_body)].decode("utf-8", "ignore")
        chunks.append({"title": title, "body": body})
    return chunks


def push_eod_buy_digest(
    target_date: str | None = None,
    *,
    force: bool = False,
    dry_run: bool = False,
    trigger: str = "eod",
) -> dict[str, Any]:
    """收集并向企微机器人推送当日全级别达标买点汇总。"""
    target_day = (target_date or _today_bj())[:10]
    if not dry_run and not force and not EOD_BSP_PUSH_ENABLED:
        return {
            "target_date": target_day,
            "sent": False,
            "delivered": True,
            "skipped": "disabled",
        }

    grouped = collect_eod_buy_signals(target_day)
    chunks = render_eod_buy_digest(target_day, grouped)
    counts = {kt: len(grouped.get(kt) or []) for kt in TARGET_PERIODS}
    total = sum(counts.values())
    entry_count = sum(
        1
        for kt in TARGET_PERIODS
        for it in (grouped.get(kt) or [])
        if bool(it.get("entry_point"))
    )

    if dry_run:
        return {
            "target_date": target_day,
            "total": total,
            "entry_count": entry_count,
            "counts": counts,
            "chunks": chunks,
            "sent": False,
            "delivered": True,
        }

    if total == 0:
        log.info("eod_bsp_digest(%s): 无达标买点，跳过推送", target_day)
        return {
            "target_date": target_day,
            "total": 0,
            "entry_count": 0,
            "counts": counts,
            "chunks_count": 0,
            "sent": False,
            "delivered": True,
            "note": "no_signals",
        }

    wecom_ok = 0
    deliveries: list[dict[str, Any]] = []
    for idx, chunk in enumerate(chunks, 1):
        records = notifier.notify(
            notifier.Message(
                event_type="alert.triggered",
                title=chunk["title"],
                body=chunk["body"],
                ref_type="eod_bsp_digest",
                ref_id=target_day,
                owner_user_id=None,
                context={
                    "event_key": f"eod_bsp_digest:{target_day}:{idx}",
                    "format": "markdown",
                    "target_date": target_day,
                    "trigger": trigger,
                },
            )
        )
        for rec in records or []:
            deliveries.append(rec)
            if (
                rec.get("channel") in ("wecom_bot", "wecom_webhook")
                and rec.get("status") == "ok"
            ):
                wecom_ok += 1

    wecom_enabled = os.environ.get("WECOM_ENABLED", "1").strip().lower() not in (
        "0",
        "false",
        "off",
        "no",
    )
    delivered = (wecom_ok > 0) or (not wecom_enabled)
    log.info(
        "eod_bsp_digest(%s): total=%d entry=%d chunks=%d wecom_ok=%d delivered=%s",
        target_day,
        total,
        entry_count,
        len(chunks),
        wecom_ok,
        delivered,
    )
    return {
        "target_date": target_day,
        "total": total,
        "entry_count": entry_count,
        "counts": counts,
        "chunks_count": len(chunks),
        "wecom_ok": wecom_ok,
        "sent": wecom_ok > 0,
        "delivered": delivered,
        "deliveries": deliveries,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="全级别 K 线加载完成后高分买点企微推送")
    parser.add_argument("--date", default="", help="目标日期 YYYY-MM-DD（默认今日北京时间）")
    parser.add_argument("--dry-run", action="store_true", help="只预览渲染结果，不发送通知")
    parser.add_argument("--force", action="store_true", help="忽略开关强制执行")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    res = push_eod_buy_digest(
        target_date=args.date or None,
        force=args.force,
        dry_run=args.dry_run,
        trigger="cli",
    )
    print(
        f"date={res['target_date']} total={res.get('total', 0)} "
        f"entry={res.get('entry_count', 0)} counts={res.get('counts', {})} "
        f"delivered={res.get('delivered')}"
    )
    if args.dry_run:
        for i, chunk in enumerate(res.get("chunks") or [], 1):
            print(f"\n===== Chunk {i} =====")
            print(chunk["title"])
            print(chunk["body"])
    return 0 if res.get("delivered", False) else 1


if __name__ == "__main__":
    sys.exit(main())
