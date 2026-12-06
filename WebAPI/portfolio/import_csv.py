# -*- coding: utf-8 -*-
"""组合成交流水 CSV 解析（纯函数，不访问数据库）。

输入约定（与 Phase 3 计划一致）：

- 首行为表头 ``date,code,side,qty,price,fee,note``，顺序固定、大小写不敏感，
  允许首尾空格；可选第 8 列 ``signal_event_id``（整数，用于逐信号盈亏）；
  分隔符按表头自动识别逗号或制表符；
- 日期 ``YYYY-MM-DD`` / ``YYYY/MM/DD``，归一为 ``YYYY-MM-DD``；
- 方向 ``buy`` / ``sell``（大小写不敏感）或中文 ``买`` / ``卖``，归一为
  ``buy`` / ``sell``；
- 代码按全包统一规则归一为 ``sh./sz./bj.`` + 6 位；``fee`` / ``note`` 可省略；
- 使用标准 ``csv.reader`` 解析，支持引号字段（note 内可含分隔符/换行）；
- 空行跳过；行号按物理行号（1 起，含表头）报告。

返回 ``{"rows": [...], "errors": [{"line", "message"}]}``：合法的行仍会返回，
调用方据此做整体校验；编码由调用方处理（本函数只接受已解码文本）。
"""

from __future__ import annotations

import csv
import io
import math
from datetime import datetime
from typing import Any

from ..news.context import normalize_code

HEADER = ("date", "code", "side", "qty", "price", "fee", "note")
SIGNAL_HEADER = HEADER + ("signal_event_id",)
_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d")
_SIDE_ALIASES = {"buy": "buy", "sell": "sell", "买": "buy", "卖": "sell"}
_MIN_COLUMNS = 5  # date, code, side, qty, price 必填
_MAX_COLUMNS = len(SIGNAL_HEADER)


def _error(line: int, message: str) -> dict:
    return {"line": int(line), "message": message}


def _number(value: Any, field: str) -> float:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是数字") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} 必须是有限数字")
    return number


def _date(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("date 不能为空")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"date 非法：{text}（应为 YYYY-MM-DD 或 YYYY/MM/DD）")


def _parse_cells(cells: list[str]) -> dict:
    """解析一行数据；非法行抛 ``ValueError``（消息直接面向用户）。"""
    cells = [cell.strip() for cell in cells]
    if len(cells) < _MIN_COLUMNS:
        raise ValueError(
            f"列数不足（至少 {_MIN_COLUMNS} 列：date,code,side,qty,price）"
        )
    if len(cells) > _MAX_COLUMNS:
        raise ValueError(f"列数过多（最多 {_MAX_COLUMNS} 列）")

    date, code_raw, side_raw, qty_raw, price_raw = cells[:_MIN_COLUMNS]
    fee_raw = cells[5] if len(cells) > 5 else ""
    note = cells[6] if len(cells) > 6 else ""
    signal_raw = cells[7] if len(cells) > 7 else ""

    date_text = _date(date)

    code = normalize_code(code_raw)
    if not code:
        raise ValueError(f"code 非法：{code_raw or '空'}")

    side = _SIDE_ALIASES.get(str(side_raw or "").strip().lower())
    if side is None:
        raise ValueError("side 必须是 buy/sell 或 买/卖")

    # 先按落库精度取整再判正，避免 0.00004 这类值取整后变成 0 仍被放行。
    qty = round(_number(qty_raw, "qty"), 4)
    if qty <= 0:
        raise ValueError("qty 必须大于 0")

    price = round(_number(price_raw, "price"), 4)
    if price <= 0:
        raise ValueError("price 必须大于 0")

    fee = round(_number(fee_raw, "fee"), 2) if fee_raw else 0.0
    if fee < 0:
        raise ValueError("fee 不能为负")

    signal_event_id = None
    if signal_raw:
        try:
            signal_event_id = int(signal_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("signal_event_id 必须是整数") from exc

    return {
        "code": code,
        "side": side,
        "qty": qty,
        "price": price,
        "fee": fee,
        "date": date_text,
        "note": note,
        "signal_event_id": signal_event_id,
    }


def parse(text: str) -> dict:
    """解析 CSV 文本；返回 ``{"rows": [...], "errors": [...]}``，从不抛异常。"""
    if not isinstance(text, str):
        return {"rows": [], "errors": [_error(1, "CSV 内容必须是文本")]}

    lines = text.lstrip("\ufeff").splitlines()

    header_index = next(
        (index for index, line in enumerate(lines) if line.strip()), None
    )
    if header_index is None:
        return {"rows": [], "errors": [_error(1, "CSV 内容为空")]}

    header_line = lines[header_index]
    delimiter = "\t" if header_line.count("\t") > header_line.count(",") else ","

    reader = csv.reader(
        io.StringIO("\n".join(lines)), delimiter=delimiter, strict=True
    )
    header: list[str] | None = None
    previous_line = 0
    while True:
        try:
            cells = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            return {
                "rows": [],
                "errors": [
                    _error(previous_line + 1, f"CSV 解析失败：{exc}")
                ],
            }
        previous_line = reader.line_num
        if any(cell.strip() for cell in cells):
            header = cells
            break
    if header is None:
        return {"rows": [], "errors": [_error(1, "CSV 内容为空")]}

    header_number = previous_line
    columns = tuple(cell.strip().lower() for cell in header)
    if columns not in (HEADER, SIGNAL_HEADER):
        return {
            "rows": [],
            "errors": [
                _error(
                    header_number,
                    f"表头必须是 {','.join(HEADER)}"
                    f"（可选第 8 列 {SIGNAL_HEADER[-1]}）",
                )
            ],
        }

    rows: list[dict] = []
    errors: list[dict] = []
    while True:
        start_line = previous_line + 1
        try:
            cells = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            # 读取器状态已不可靠，记录当前物理行后停止；后续行宁可丢弃也
            # 不能被静默并入畸形字段当成有效行。
            errors.append(_error(start_line, f"CSV 解析失败：{exc}"))
            break
        previous_line = reader.line_num
        if not any(cell.strip() for cell in cells):
            continue
        try:
            row = _parse_cells(cells)
        except ValueError as exc:
            errors.append(_error(start_line, str(exc)))
            continue
        rows.append({"line": start_line, **row})

    return {"rows": rows, "errors": errors}
