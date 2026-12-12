# -*- coding: utf-8 -*-
"""股池配置测试（纯静态，不触网、不连库）。

覆盖 Task 10 对 ``Data/ingest_config.all_stocks.json`` 的三条约束：

1. 扩展后的股池恰好 200 只，每只只声明日线 ``K_DAY`` + 前复权 ``QFQ``；
2. 配置显式声明数据源 ``mairui``（不依赖命令行 ``--source``）；
3. 所有代码均为项目规范格式 ``exch.NNNNNN``（如 ``sz.000001``）。

配置由 ``Data/gen_stock_list.py --limit 200`` 生成，本测试只读 JSON。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "Data" / "ingest_config.all_stocks.json"
)

#: 项目内统一的股票代码格式（交易所小写 + 6 位数字）。
_CODE_RE = re.compile(r"^(sh|sz|bj)\.\d{6}$")


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def test_config_has_200_stocks():
    """股池恰好 200 只、无重复，且每只只要求日线前复权。"""
    stocks = load_config()["stocks"]

    assert len(stocks) == 200
    assert len({s["code"] for s in stocks}) == 200
    assert all(s["kl_types"] == ["K_DAY"] for s in stocks)
    assert all(s["autypes"] == ["QFQ"] for s in stocks)


def test_config_declares_source_mairui():
    """配置自身声明麦蕊主源（灌数命令可省略 ``--source``）。"""
    assert load_config().get("source") == "mairui"


def test_all_codes_are_normalized_format():
    """所有代码均为 ``exch.NNNNNN``，不含麦蕊原始 ``000001.SZ`` 形态。"""
    codes = [s["code"] for s in load_config()["stocks"]]

    assert [c for c in codes if not _CODE_RE.match(c)] == []
