# -*- coding: utf-8 -*-
"""
主 agent 路由器 — 一次 LLM 调用完成 intent 路由 + 实体抽取（design §8.2）。

职责与边界：
- 把用户最新问题路由到 structure / analysis / market / monitor / helper / fallback；
- 顺带抽取股票代码（统一走 `meta_sync.normalize_code`）与周期；
- 缺 code/period 时继承上一轮 `last_code` / `last_period`；
- 置信度低于 `router_confidence_min` 或 agent 未知时返回 `clarify` 反问，
  调用方看到 clarify 非空就不应转交下游 agent；
- LLM 不可用（`LLMError`）或输出不可解析时用关键词正则兜底，保证问答链路
  不因路由失败而中断。

模式由 `wecom_setting.router_mode` 控制（默认 `tools`，设置默认表中刻意不含该键）：
- tools：一次 `chat()`，只挂 `route` 单函数并强制 `tool_choice`；
- json ：prompt 要求输出单个 JSON 对象，容忍 markdown 代码围栏。
"""

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Optional

from .. import llm_client, meta_sync
from ..wecom import settings as wecom_settings
from .registry import AGENTS


# 置信度不足/agent 未知时的固定反问句（模型未给 reply_if_unclear 时使用）
DEFAULT_CLARIFY = "您想问的是单只股票的结构、全市场的信号，还是您监控的票？"


@dataclass
class RouteResult:
    """路由结果；`clarify` 非空表示需要反问，不应转交 agent。"""

    agent_key: str
    code: Optional[str] = None
    period: Optional[str] = None
    confidence: float = 0.0
    clarify: Optional[str] = None


# ---------------------------------------------------------------------------
# 实体归一
# ---------------------------------------------------------------------------

# 周期词表：模型可能返回 1d/30m，也可能返回中文别名
_PERIOD_ALIASES: dict[str, set[str]] = {
    "1d": {"1d", "d", "day", "daily", "日", "日线", "天"},
    "1w": {"1w", "w", "week", "weekly", "周", "周线"},
    # 1 分钟不在支持范围内，故 "1m" 一律按「月」处理
    "1M": {"1m", "1mo", "1month", "month", "monthly", "月", "月线"},
    "5m": {"5m", "5min", "5分钟", "五分钟"},
    "15m": {"15m", "15min", "15分钟", "十五分钟"},
    "30m": {"30m", "30min", "30分钟", "三十分钟"},
    "60m": {"60m", "60min", "60分钟", "六十分钟"},
}

_MINUTE_WORD_RE = re.compile(r"(?<!\d)(\d{1,2})\s*分钟")
_MINUTE_LATIN_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*(?:min|m)(?![a-z])", re.IGNORECASE
)
_SUPPORTED_MINUTES = {5, 15, 30, 60}

# 6 位裸码 / sh600000 / 600000.SH 等写法；归一交给 meta_sync，避免自建前缀表
_CODE_TEXT_RE = re.compile(
    r"(?<!\d)(?:(?:sh|sz|bj)\.?\d{6}|\d{6}\.(?:sh|sz|bj)|\d{6})(?!\d)",
    re.IGNORECASE,
)


def _normalize_period(raw: Any) -> Optional[str]:
    """把模型返回的周期文本归一到 1d/1w/1M/5m/15m/30m/60m。"""
    if raw is None:
        return None
    compact = re.sub(r"\s+", "", str(raw)).lower()
    if not compact:
        return None
    for period, aliases in _PERIOD_ALIASES.items():
        if compact in aliases:
            return period
    return None


def _extract_period(text: str) -> Optional[str]:
    """从自然语言问题里抽取周期；分钟优先，避免被「月」等单字规则截断。"""
    # 分钟匹配保留原空白：否则「600000 30分钟」拼成连续数字，无法区分代码与周期
    source = re.sub(r"\s+", " ", text or "")
    compact = re.sub(r"\s+", "", source)
    if not compact:
        return None

    for regex in (_MINUTE_WORD_RE, _MINUTE_LATIN_RE):
        for match in regex.finditer(source):
            minutes = int(match.group(1))
            if minutes in _SUPPORTED_MINUTES:
                return f"{minutes}m"

    # 明确带「线/K/图」的周期词
    if re.search(r"日线|日k|日图", compact, re.IGNORECASE):
        return "1d"
    if re.search(r"周线|周k|周图", compact, re.IGNORECASE):
        return "1w"
    if re.search(r"月线|月k|月图", compact, re.IGNORECASE):
        return "1M"

    # 单字别名：排除「今天/明天/上周/本月」等时间词与「周一/月份」等非周期用法
    if re.search(r"(?<![今明昨前后每几本上下当星])日(?![期子线])", compact):
        return "1d"
    if re.search(r"(?<![今明昨前后每几本上下当])天(?![气数天])", compact):
        return "1d"
    if re.search(
        r"(?<![本上下每这那一两三四五六七八九十])周(?![一二三四五六日末围边年])",
        compact,
    ):
        return "1w"
    if re.search(
        r"(?<![本上下每这那一两三四五六七八九十个])月(?![份底初中])", compact
    ):
        return "1M"
    return None


def _extract_code(text: str) -> Optional[str]:
    """从问题里取第一个股票代码并归一；没有或无法归一返回 None。"""
    match = _CODE_TEXT_RE.search(text or "")
    if not match:
        return None
    return meta_sync.normalize_code(match.group(0))


def _clean_text(value: Any) -> Optional[str]:
    """模型字段转干净文本；空串 / null / none / nan 视为未提供。"""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text or text.lower() in ("none", "null", "nan"):
        return None
    return text


def _to_float(value: Any, default: float = 0.0) -> float:
    """容错转 float；非法值或 NaN/inf 用默认值。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


# 追问句前缀：只有这类指代词开头的问句才允许沿用上一轮标的
_FOLLOWUP_PREFIXES = ("那", "它", "这个", "这只", "那只", "继续", "再看", "然后", "还有")

# 首尾标点/空白（判断追问时剥掉，避免「平安银行？」影响长度/前缀判断）
_EDGE_PUNCT = " \t\r\n，。！？!?、；;：:,.·\"'“”‘’（）()《》<>【】[]"


def _is_followup(question: str) -> bool:
    """判断问题是否在指代上一轮标的。

    规则（与任务裁定一致）：去掉首尾标点后，以「那/它/这个/这只/那只/继续/
    再看/然后/还有」开头，或不超过 8 个字且含「呢」。其余问句（尤其只给名称
    的问句）不得继承 last_code，应交下游 search_stock 解析名称。
    """
    text = (question or "").strip(_EDGE_PUNCT)
    if not text:
        return False
    if text.startswith(_FOLLOWUP_PREFIXES):
        return True
    return len(text) <= 8 and "呢" in text


def _resolve_entities(
    agent_key: str,
    raw_code: Any,
    raw_period: Any,
    question: str,
    last_code: Any,
    last_period: Any,
) -> tuple[Optional[str], Optional[str]]:
    """归一 code/period，并按「模型 → 问题 → 上一轮 → 默认」补全。"""
    raw_code_text = _clean_text(raw_code)
    if raw_code_text is not None:
        # 模型明确给了 code：归一失败先看问题里的显式数字代码，仍无则为 None；
        # 该分支永不回填 last_code，避免把名称问句错接到上一只票。
        code = meta_sync.normalize_code(raw_code_text)
        if code is None:
            code = _extract_code(question)
    else:
        # 模型没给：问题里有显式代码就用；没有则仅在追问句里继承上一轮标的。
        code = _extract_code(question)
        if code is None and _is_followup(question):
            code = meta_sync.normalize_code(_clean_text(last_code))

    period = _normalize_period(raw_period)
    if period is None:
        period = _extract_period(question)
    if period is None:
        period = _normalize_period(last_period)

    # 仅当用户本轮给了标的或问的是结构问题时才默认日线；
    # 全市场/帮助/监控等问题保持 None，避免下游误用周期。
    gave_stock = _extract_code(question) is not None
    if period is None and (gave_stock or agent_key == "structure"):
        period = "1d"
    return code, period


# ---------------------------------------------------------------------------
# 提示词与工具 Schema
# ---------------------------------------------------------------------------

_ROUTE_SYSTEM = """# Role: 企业微信股票问答主路由器
你的唯一任务是把用户最新问题路由到最合适的一个 agent，并抽取股票代码与周期。
只做路由，不回答业务问题。

## 可选 agent
- structure：单只股票/指数的缠论结构、走势位置、笔/线段/中枢/买卖点分析，以及缠论理论逻辑与计算规则问答；
- analysis：单只股票的**综合分析**（结构 + 多级别 + 资金 + 板块 + 情绪 + 因子 +
  历史胜率，证据链与分轴结论）；用户要「综合分析/全面分析/深挖/证据链」时选它；
- market：全市场近期新出现的买卖点或形态信号、当前市场行情阶段（上升/震荡轮动/筑底/下跌）、主线板块与龙头、题材退潮期判断与应对；
- monitor：自选股管理与**个人盘中缠论走势监测**（绑定/解绑/查看监测个股或指数）；
- ops：系统操作（设置/查看/停用价格条件预警、改代码/推送代码提案等，具体工具权限由服务端判定）；
- helper：系统怎么用、命令、能力与推送时点；
- fallback：与上述无关的通用问题。

## 实体
- code：只在用户明确给出股票代码时填写（6 位数字或带 sh/sz/bj 前缀），
  不要猜代码；用户只给名称时不填，由下游 search_stock 解析。
- period：用户明确提到周期时填写：1d(日/日线)、1w(周/周线)、1M(月/月线)、
  5m/15m/30m/60m(分钟)；未提及时不填。
- confidence：0-1，表示路由把握。
- reply_if_unclear：把握低时给用户的一句反问，否则留空。

## 判定要点
- 问某只股票「现在什么结构/处在什么位置/有没有买点」或缠论理论规则（中枢/背驰/买卖点）→ structure；
- 问某只股票「综合分析/全面分析/值不值得/证据链/把资金板块因子都看一遍」→ analysis；
- 问「今天/最近全市场有哪些新信号」或「当前市场行情阶段/主线板块与龙头/题材退潮期怎么应对」→ market；
- 问「自选/监控里有什么、加自选」或「绑定/解绑/查看XX的缠论监测」→ monitor；
- 问「设个跌破/突破 X 提醒」「条件单」「查看/停用/删除我的提醒」「改代码/加功能/推送代码」→ ops；
- 问「怎么用/有哪些命令/推送时间」→ helper；
- 其他闲聊或无法归类 → fallback。"""

_JSON_INSTRUCTION = """

## 输出格式
只输出一个 JSON 对象，不要 markdown 围栏、不要解释：
{"agent_key": "structure|analysis|market|monitor|ops|helper|fallback", "code": "600000", "period": "1d", "confidence": 0.9, "reply_if_unclear": ""}
code/period 未提及时省略或给 null。"""

_ROUTE_TOOL = {
    "type": "function",
    "function": {
        "name": "route",
        "description": "把用户问题路由到唯一 agent，并抽取股票代码与周期。",
        "parameters": {
            "type": "object",
            "properties": {
                "agent_key": {
                    "type": "string",
                    "enum": list(AGENTS.keys()),
                    "description": "目标 agent",
                },
                "code": {
                    "type": "string",
                    "description": "用户明确提到的股票代码（6 位或带 sh/sz/bj 前缀）",
                },
                "period": {
                    "type": "string",
                    "description": "周期：1d/1w/1M/5m/15m/30m/60m；未提及时省略",
                },
                "confidence": {
                    "type": "number",
                    "description": "路由置信度 0-1",
                },
                "reply_if_unclear": {
                    "type": "string",
                    "description": "置信度低时给用户的反问句",
                },
            },
            "required": ["agent_key", "confidence"],
        },
    },
}


# ---------------------------------------------------------------------------
# LLM 调用
# ---------------------------------------------------------------------------

def _build_messages(question: str, history: list[dict], json_mode: bool) -> list[dict]:
    """system + 历史 + 当前问题；历史原样保留为多轮上下文。"""
    system = _ROUTE_SYSTEM + (_JSON_INSTRUCTION if json_mode else "")
    messages: list[dict] = [{"role": "system", "content": system}]
    for item in history or []:
        if isinstance(item, dict):
            messages.append(item)
    messages.append({"role": "user", "content": question or ""})
    return messages


def _parse_json_object(text: Any) -> dict:
    """解析模型输出：容忍 ```json 围栏与前后解释文字；失败抛 ValueError。"""
    raw = str(text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s*```$", "", raw)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # 模型偶尔在 JSON 前后加一句话：截取第一个 { 到最后一个 }
        start, end = raw.find("{"), raw.rfind("}")
        if start == -1 or end <= start:
            raise
        data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("路由结果不是 JSON 对象")
    return data


def _route_tools(question: str, history: list[dict]) -> dict:
    """tools 模式：一次 chat() + 强制 route 工具。"""
    response = llm_client.chat(
        _build_messages(question, history, json_mode=False),
        tools=[_ROUTE_TOOL],
        timeout=30,
        tool_choice={"type": "function", "function": {"name": "route"}},
        scene="agent",
    )
    if not isinstance(response, dict):
        raise ValueError("LLM 响应不是对象")
    tool_calls = response.get("tool_calls") or []
    if not tool_calls:
        raise ValueError("模型未返回 route 工具调用")
    arguments = tool_calls[0].get("arguments")
    if isinstance(arguments, dict):
        data = arguments
    else:
        data = json.loads(arguments or "")
    if not isinstance(data, dict):
        raise ValueError("route 参数不是 JSON 对象")
    return data


def _route_json(question: str, history: list[dict]) -> dict:
    """json 模式：不带 tools，要求单个 JSON 对象。"""
    response = llm_client.chat(
        _build_messages(question, history, json_mode=True),
        timeout=30,
        scene="agent",
    )
    if not isinstance(response, dict):
        raise ValueError("LLM 响应不是对象")
    return _parse_json_object(response.get("content"))


# ---------------------------------------------------------------------------
# 关键词兜底与结果组装
# ---------------------------------------------------------------------------

def _keyword_fallback(
    question: str, last_code: Any = None, last_period: Any = None
) -> RouteResult:
    """LLM 失败/输出不可解析时的确定性兜底（design §8.2 正则规则）。"""
    text = question or ""
    if re.search(
        r"预警|条件单|价格提醒|设.*提醒|跌破|突破.*提醒|改代码|修改代码|加个功能|加.*功能|推送代码|push|重启服务|删除.*规则|停用.*提醒",
        text,
        re.IGNORECASE,
    ):
        agent_key = "ops"
    elif re.search(r"帮助|help", text, re.IGNORECASE):
        agent_key = "helper"
    elif re.search(r"绑定.*缠论|解绑.*缠论|取消.*缠论|缠论.*监测|监控|自选", text):
        agent_key = "monitor"
    elif re.search(r"综合分析|全面分析|深度分析|证据链|多维度分析", text):
        # 显式「综合分析」优先于 market：否则「今天 600000 综合分析」会被
        # 「今天」抢走成市场扫描。普通「分析/看一下」仍走 structure。
        agent_key = "analysis"
    elif re.search(r"今天|新.*(买|卖)|退潮|主线|龙头|行情阶段|什么行情|市场阶段|轮动|筑底", text, re.DOTALL):
        agent_key = "market"
    elif _CODE_TEXT_RE.search(text) or re.search(r"看|分析|缠论|中枢|买卖点|背驰|线段|分型", text):
        agent_key = "structure"
    else:
        agent_key = "fallback"

    code, period = _resolve_entities(
        agent_key, None, None, text, last_code, last_period
    )
    # 兜底是启发式结果：clarify 留空直接放行，confidence 标记为中等把握
    return RouteResult(
        agent_key=agent_key,
        code=code,
        period=period,
        confidence=0.5,
        clarify=None,
    )


def _get_setting(key: str, default: Any) -> Any:
    """读设置；设置库暂不可用时按默认值继续，不打断整条问答链路。"""
    try:
        return wecom_settings.get_setting(key, default)
    except Exception:
        return default


def _route_mode() -> str:
    mode = _get_setting("router_mode", "tools")
    return "json" if str(mode or "").strip().lower() == "json" else "tools"


def _confidence_min() -> float:
    return _to_float(_get_setting("router_confidence_min", 0.6), 0.6)


def _decision_to_result(
    decision: dict,
    question: str,
    last_code: Any,
    last_period: Any,
) -> RouteResult:
    """校验模型决策并补全实体；低置信度/未知 agent 转 clarify。"""
    agent_key = _clean_text(decision.get("agent_key")) or ""
    confidence = _to_float(decision.get("confidence"), 0.0)
    code, period = _resolve_entities(
        agent_key,
        decision.get("code"),
        decision.get("period"),
        question,
        last_code,
        last_period,
    )

    if agent_key not in AGENTS or confidence < _confidence_min():
        clarify = _clean_text(decision.get("reply_if_unclear")) or DEFAULT_CLARIFY
        return RouteResult(
            agent_key="fallback",
            code=code,
            period=period,
            confidence=confidence,
            clarify=clarify,
        )

    return RouteResult(
        agent_key=agent_key,
        code=code,
        period=period,
        confidence=confidence,
        clarify=None,
    )


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def route(
    question: str,
    history: list[dict],
    last_code: Optional[str],
    last_period: Optional[str],
) -> RouteResult:
    """路由一条用户问题；任何 LLM/解析失败都退回关键词兜底。"""
    question = question or ""
    history = history or []

    try:
        if _route_mode() == "json":
            decision = _route_json(question, history)
        else:
            decision = _route_tools(question, history)
    except llm_client.LLMError:
        # 配置缺失/网络失败：直接关键词兜底
        return _keyword_fallback(question, last_code, last_period)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        # tool_calls 缺失、arguments 非 JSON、JSON 非对象等 → 同样兜底
        return _keyword_fallback(question, last_code, last_period)

    return _decision_to_result(decision, question, last_code, last_period)
