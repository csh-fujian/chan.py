# -*- coding: utf-8 -*-
"""麦蕊接口的字段口径工具（Task 2.0 实测裁定的公共实现）。

Phase 2 的四个采集脚本都要处理三类历史遗留问题，集中在这里实现，
避免四份各写一遍、口径漂移：

1. **时间戳格式不一**（``_raw/实测记录-phase2接口.md`` §2.5）：

   - ``/hibk/*``、``/hizj/*``：``2026-12-1115:39:57``（**日期与时刻之间无空格**）
   - ``/hsrl/ssjy/all/``：``2026-12-11 15:00:00``
   - ``/hsstock/history/transaction/``：``2026-12-11``（纯日期）

2. **代码形态不一**（§2.3）：股池 2024 年前返回 ``sz000010``（无点），
   近期返回 ``000010``（纯 6 位），列表接口返回 ``000001.SZ``。

3. **数值字段可能是空串 / 0 占位**：统一转 ``None`` 而不是 0
   （0 与「没取到」在质量门与回测里语义完全不同）。

本模块只做纯函数转换，不发请求、不碰数据库。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

#: 采集时刻统一用北京时间：``collected_at`` 若各表各取本机时区，跨表对账
#: 会出现「同一时刻不同字符串」；统一带 ``+08:00`` 偏移，读的人不用猜时区。
_BEIJING_TZ = timezone(timedelta(hours=8))

#: 时间戳的日期前缀（有空格无空格都能取到）。
_DATE_PREFIX_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")

#: 带点的交易所前缀：``sz000010`` / ``sh600000`` / ``bj920113``。
_PREFIXED_CODE_RE = re.compile(r"^(sh|sz|bj)(\d{6})$", re.IGNORECASE)

#: 后缀形态：``000001.SZ``。
_SUFFIXED_CODE_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$", re.IGNORECASE)

#: 项目内已带点的形态：``sz.000001``。
_DOTTED_CODE_RE = re.compile(r"^(sh|sz|bj)\.(\d{6})$", re.IGNORECASE)

#: 纯 6 位数字。
_BARE_CODE_RE = re.compile(r"^\d{6}$")

#: 纯代码的交易所推断（按 A 股现行号段；不确定时返回 None）。
_BARE_CODE_MARKET = (
    (("60", "68"), "sh"),
    (("00", "30"), "sz"),
    (("43", "83", "87", "88", "92"), "bj"),
)


def trade_date_of(raw) -> str | None:
    """从麦蕊时间戳取交易日 ``YYYY-MM-DD``；不可解析时返回 ``None``。

    只取日期前缀，**不校验它是否为交易日**——实测表明服务端返回的
    ``t`` 已是数据所属交易日（周日请求拿到的是周五的 ``t``），
    调用方不需要再跑交易日历映射。

    >>> trade_date_of("2026-12-1115:39:57")
    '2026-12-11'
    >>> trade_date_of("2026-12-11 15:00:00")
    '2026-12-11'
    >>> trade_date_of("2026-12-11")
    '2026-12-11'
    >>> trade_date_of(None) is None
    True
    """
    if raw is None:
        return None
    match = _DATE_PREFIX_RE.match(str(raw).strip())
    if not match:
        return None
    return "-".join(match.groups())


def normalize_stock_code(raw) -> str | None:
    """麦蕊代码归一为项目格式 ``sz.000001``；无法识别时返回 ``None``。

    支持的输入形态（实测覆盖）：

    - ``000001.SZ``（列表接口）
    - ``sz000010``（2024 年前的股池，见 §2.3）
    - ``sz.000001``（项目内部格式，原样返回）
    - ``000001``（近期股池，按号段推断交易所：60/68→sh、00/30→sz、43/83/87/88/92→bj）

    推断不出交易所的纯代码返回 ``None``，由调用方决定跳过还是告警——
    绝不猜一个交易所出来（错误的 ``sh.000001`` 会污染整条资金流序列）。
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None

    match = _DOTTED_CODE_RE.match(text)
    if match:
        return f"{match.group(1).lower()}.{match.group(2)}"

    match = _SUFFIXED_CODE_RE.match(text)
    if match:
        return f"{match.group(2).lower()}.{match.group(1)}"

    match = _PREFIXED_CODE_RE.match(text)
    if match:
        return f"{match.group(1).lower()}.{match.group(2)}"

    if _BARE_CODE_RE.match(text):
        for prefixes, market in _BARE_CODE_MARKET:
            if text.startswith(prefixes):
                return f"{market}.{text}"
        return None
    return None


def num_or_none(value) -> float | None:
    """数值字段转 ``float``；``None``/空串/不可解析时返回 ``None``。

    与 ``MairuiAPI._num`` 的区别：那里缺失按 0.0（K 线字段的业务默认），
    这里按 ``None``（「没取到」不能伪装成 0）。
    """
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def int_or_none(value) -> int | None:
    """整数计数字段（``lbc``/``ts``/``zbc``）转 ``int``；不可解析返回 ``None``。"""
    number = num_or_none(value)
    if number is None:
        return None
    try:
        return int(number)
    except (TypeError, ValueError, OverflowError):
        return None


def now_beijing_iso(timespec: str = "seconds") -> str:
    """当前北京时间 ISO 文本（各表 ``collected_at`` 的统一口径）。

    只做格式化，不参与任何业务判断；放在这里是为了避免四个采集脚本各自
    ``datetime.now()``（本机时区）造成跨表 ``collected_at`` 不一致。
    """
    return datetime.now(_BEIJING_TZ).isoformat(timespec=timespec)


def today_beijing() -> date:
    """当前北京时间的日期（「最近交易日」回退用）。

    主机若在非 UTC+8 时区，``date.today()`` 会在跨日窗口里差一天，
    导致回退出来的交易日与北京时间不一致。
    """
    return datetime.now(_BEIJING_TZ).date()
