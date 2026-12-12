# -*- coding: utf-8 -*-
"""免责声明与合规护栏 — 全站唯一来源。

三处历史定义（`bsp_grade.DISCLAIMER`、`wecom/pushers/common.DISCLAIMER`、
`agents/tools/signal_outcome._DISCLAIMER`）在此统一，**字符串值逐字保持不变**
（前端与 `Debug/test_push_renderer.py` 写死了这些串）。

红线：
1. 每条结论附 ``DISCLAIMER``；
2. 不出现「推荐买入」「满仓」「必涨」「稳赚」「国家队」等承诺/误导性词汇。

``assert_no_forbidden`` 只供测试与生成后校验使用；LLM 输出不可控，运行时不要
直接对模型输出抛异常（应记 warning 并标记），故本模块不自动挂钩任何调用链。
"""

from __future__ import annotations

# 证据侧的通用免责声明（与 bsp_grade.py 原字面量逐字一致，无句号）。
DISCLAIMER = "证据充分度，不构成投资建议"

# 历史统计类结论的免责声明（与 signal_outcome.py 原字面量逐字一致，含句号）。
HISTORICAL_DISCLAIMER = "以上为历史统计，不构成投资建议。"

# 禁止出现的词汇：承诺收益、仓位指令或不可验证的归因（「国家队」风险最高）。
FORBIDDEN_WORDS = ("推荐买入", "满仓", "必涨", "稳赚", "国家队")


def assert_no_forbidden(text: str) -> None:
    """校验 ``text`` 不含 :data:`FORBIDDEN_WORDS` 中的任何词。

    命中即抛 :class:`ValueError`，消息列出所有命中的词，便于测试定位。
    仅用于测试与生成后校验，勿在运行时对 LLM 输出直接调用。
    """
    hits = [word for word in FORBIDDEN_WORDS if word in (text or "")]
    if hits:
        raise ValueError("文本含禁用词：%s" % "、".join(hits))
