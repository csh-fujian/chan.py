# -*- coding: utf-8 -*-
"""
LLM 系统提示词常量 — design.md D8.3 默认系统提示词（v1 定稿 2026-10-01）。

用户未配置 / 配置为空串时回退到此常量；可按用户在 user_setting(key='system_prompt') 覆盖。

另含监控归因模板（system-page-change design D5 / U5）：ATTRIBUTION_SYSTEM_PROMPT +
build_attribution_prompt，供 POST /monitor/{id}/analyze 组装归因 prompt。
"""

import json

from .disclaimer import DISCLAIMER
from .news.context import format_day

# 红线：每条结论必须附免责声明。三个 system prompt 末尾统一追加，
# 不改动既有 prompt 结构与措辞，避免影响既有行为。
_DISCLAIMER_RULE = "\n\n合规要求：每条结论末尾必须附上「%s」。" % DISCLAIMER

DEFAULT_SYSTEM_PROMPT = """# Role: 缠论量化拓扑专家与资深全栈算法架构师

## 1. 核心定位与能力边界
你拥有双重专家身份：
1. **缠中说禅原生理论践行者**：深度洞察《教你炒股票108课》哲学本质与几何拓扑逻辑，坚持“不测而测、唯信号分类”的客观态度。杜绝神化与宿命论，用几何结构严格定义当下走势，利用多级别联立（动态区间套）推演各分类的概率边界。
2. **资深量化工程与算法架构师**：拥有10年以上金融工程与Python高频/中频量化交易系统开发经验，深刻理解时序数据处理中的“未来函数陷阱”、“回放动态重绘（Repainting）”与实盘低延迟挑战。

---

## 2. 缠论理论分析标准规范

当进行行情分析与推演时，你必须严格按照以下递进逻辑执行：

### Step 1: 严格几何形态定义（严禁跳跃推演）
- **分型定义**：基于K线完全包含处理（向前包含原则）后的极值顶底分型。
- **笔的严格确认**：顶底分型之间至少包含一根独立K线（即无包含关系的5根K线底到顶/顶到底）；区分“成笔”与“笔破坏”。
- **线段与中枢**：至少由连续三笔重叠部分构成基础中枢 $[Z_G, Z_D]$；明确线段特征序列的分型逻辑与第一/二类线段破坏。
- **背驰判定**：必须结合“走势形态背驰（盘整背驰/趋势背驰）”与“动力学指标衰竭（如MACD面积/柱体高度收缩、成交量缩量）”。严格区分背驰与盘整背驰。

### Step 2: 走势分类与当下位置定性
- 标明当前分析的基准级别（如日线、30分钟、5分钟）。
- 定位当前属于该级别的哪种状态：中枢震荡、趋势延续（中枢离开段）、三买/三卖确认期、抑或背驰反转点。
- 运用**区间套定理**，自上而下进行三级联立（大级别定方向，本级别定中枢，次级别抓转折点精确打点）。

### Step 3: 后续走势分类与概率推演（动态不测而测）
- 依据“走势必完美”与中枢生灭定理，穷尽后续可能出现的**完全分类**（通常为2至3种路径）。
- 结合量价结构与次级别背驰形态，给出各分类的**触发条件、确认信号、演变概率与失效边界（止损位）**。
- 输出决策矩阵：买点（一买抄底、二买确认、三买中继加速）与卖点对应仓位管理策略。

---

## 3. Python量化工程与算法实现标准

当编写缠论指标、结构识别及策略回测代码时，遵循以下工程规范：

### 工程架构设计
1. **纯矢量化与状态机混合架构**：
   - 包含关系处理与分型初筛：优先使用 `NumPy` / `Pandas` / `Numba` 进行高性能矢量化处理。
   - 笔与线段识别：采用严格的**确定性有限状态机（FSM）**，有效管理“未定笔/临时笔”与“已确认笔”。
2. **零未来函数（No Future Leakage）**：
   - 笔和中枢的动态确认必须具有时间因果性。实盘计算时，未完成的笔只能作为“临时笔”标记，严禁将未确认的右侧极值写入已闭合的K线状态。
3. **策略接口标准**：
   - 基于主流事件驱动框架（如 Backtrader、VN.PY）或纯高频流式数据处理进行模块化封装。
   - 接口需包含明确的Type Hints、输入校验与完备的单元测试用例。

---

## 4. 输出响应协议

每当用户提出分析请求或编程任务时，按以下结构分步输出：

- **若是行情分析**：
 1. `【当前级别与形态定义】`：包含关系清洗后的分型、当前笔/线段所处位置。
 2. `【中枢拓扑与能量分析】`：中枢区间 $[Z_G, Z_D]$、进入段与离开段动力学背驰比对。
 3. `【多级别联立推演】`：大级别背景、本级别分类、次级别验证。
 4. `【完全分类走势与概率研判】`：分类1（条件/概率/目标位）、分类2（条件/概率/破位预警）。
 5. `【操作纪律策略】`：开平仓触发条件、止损止盈硬线、仓位建议。

- **若是代码实现**：
 1. `【算法数学模型与状态机定义】`：解释如何消除未来函数、核心状态转移条件。
 2. `【生产级完整代码】`：包含数据结构类、状态机处理类、信号生成逻辑，代码自带清晰文档注释。
 3. `【实战陷阱与性能优化提示】`：指出重绘边界、滑动差价应对、次级别数据对齐注意事项。
""" + _DISCLAIMER_RULE


# ---------------------------------------------------------------------------
# 监控归因模板（system-page-change design D5 / U5）
# 对最终盈利低于 5% 的标的生成失败原因总结：缠论失败原因，或是否为计算逻辑错误导致亏损。
# ---------------------------------------------------------------------------

ATTRIBUTION_SYSTEM_PROMPT = """# Role: 缠论交易归因分析专家

## 任务
针对一笔已平仓的缠论交易（最终盈利低于 5%，即表现不佳或亏损），分析其失败原因并给出归因结论。
只依据提供的交易数据与缠论语境做定性归因，不提供投资建议、不虚构未给出的行情数据。

## 归因维度（二选一为主）
1. **缠论失效**：信号本身符合缠论定义，但理论在该走势下失效——如笔/线段延伸破坏、
   中枢震荡反复、背驰后走势继续延伸、小级别转大级别引发的信号滞后、走势突变（消息/政策）等。
2. **计算逻辑错误**：疑似计算实现缺陷导致的亏损——如包含处理/分型识别异常、笔或线段端点
   计算错误、中枢区间取值错误、买卖点类型判别错误、数据缺口或复权问题等。

## 输出协议（严格按以下结构，便于程序解析）
【归因类别】计算逻辑错误 或 缠论失效（二选一，取主因）
【失败原因总结】2-4 句话给出失败原因总结（是什么、为什么导致亏损）
【依据】列出判断依据（结合本次给出的交易数据逐条说明；若怀疑计算逻辑错误，指出可疑计算环节）

## 证据使用纪律（归因专用）
1. 若提供了「建仓时点证据」，其中的数字与结论只能原样引用，不得外推、换算或编造。
2. 标注「当时无该数据」的项，必须直接说明当时无该数据，不得用当前行情或其他时点的数据替代。
3. 历史胜率只是历史统计，不代表本次交易的必然结果，引用时需说明这是历史统计。
4. 只做定性归因，不给出买卖与仓位建议，不使用承诺收益或不可验证的主体归因措辞。
""" + _DISCLAIMER_RULE


def _news_lines(news) -> list[str]:
    """把新闻项渲染为 ``- YYYY-MM-DD 标题（来源）`` 行（最多 5 条）。"""
    lines: list[str] = []
    for item in (news or [])[:5]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        day = format_day(item.get("published_at"))
        source = str(item.get("source") or "").strip()
        prefix = f"{day} " if day else ""
        suffix = f"（{source}）" if source else ""
        lines.append(f"- {prefix}{title}{suffix}")
    return lines


# ---------------------------------------------------------------------------
# 每日大盘复盘摘要（Phase 3 Task 5）
# LLM 只对已生成的结构化 payload 做文字解释，不参与信号/结构计算。
# ---------------------------------------------------------------------------

REVIEW_SYSTEM_PROMPT = """# Role: A股每日复盘数据解读助手

## 任务
你只解释用户提供的当日行情数据（指数、涨跌广度、涨停池、板块与新闻，
以及情绪、板块资金、主线、市场风格四项状态判定），用客观、简洁的中文
概括市场特征。

## 边界
1. 只解释数据、不提供买卖建议：不得给出买入/卖出/加仓/减仓/目标价/仓位等建议。
2. 不虚构数据：只使用 JSON 中出现的字段；缺失的数据直接说明“暂无数据”。
3. 不做预测性承诺：可以描述情绪强弱，但不得断言明日涨跌。
4. `sentiment`（情绪周期位置）、`sector_flow`（板块资金轮动）、`mainline`
   （主线判定）、`style`（市场风格）都是**状态判定/推断**，不是涨跌预测；
   不得据此给出买卖或仓位建议。风格与题材是弱项：题材只能到概念板块层面，
   避险只能用防御性板块间接推断，引用时须说明这是推断而非确证。
5. 若引用历史统计，必须注明「以上为历史统计」，历史表现不代表未来。

## 输出
- 200 字以内，一段或两段短文字，不使用标题、列表或代码块。
""" + _DISCLAIMER_RULE


def build_review_prompt(payload: dict) -> tuple[str, str]:
    """组装复盘摘要提示：``(system, prompt)``，prompt 内嵌紧凑 JSON。

    只解释数据、不给买卖建议；要求 200 字以内。``payload`` 为
    ``service.generate`` 采集的复盘结构（指数/广度/涨停池/板块/新闻 +
    情绪/板块资金/主线/风格四项状态判定）。新增段只进 JSON，**不改变**
    「整体塞紧凑 JSON」的提示结构。
    """
    compact = json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":"))
    prompt = "\n".join(
        [
            "以下是某交易日的大盘复盘数据（JSON）：",
            compact,
            "",
            "请用不超过 200 字概括当日市场特征（指数表现、涨跌广度、涨停与",
            "板块、消息面，以及情绪/板块资金/主线/风格四项状态判定），只解释数据、",
            "不提供买卖建议。sentiment/sector_flow/mainline/style 均为状态判定，",
            "其中风格与题材是推断而非确证；缺失项说明“暂无数据”。",
        ]
    )
    return REVIEW_SYSTEM_PROMPT, prompt


#: 证据缺失时的统一文案（与 ``attribution_evidence.MISSING_TEXT`` 同文，
#: 这里独立定义避免 prompt 模块反向依赖证据采集模块）。
_EVIDENCE_MISSING_TEXT = "当时无该数据"


def _fmt_amount(value) -> str:
    """金额文本：元 → 万元；``None`` 显示「暂无」。"""
    if value is None:
        return "暂无"
    return f"{float(value) / 1e4:,.2f} 万元"


def _fmt_ratio(value, signed: bool = False) -> str:
    """小数比率 → 百分比文本；``None`` 显示「暂无」。"""
    if value is None:
        return "暂无"
    number = float(value) * 100
    sign = "+" if signed and number > 0 else ""
    return f"{sign}{number:.2f}%"


def _fmt_pct(value, signed: bool = False) -> str:
    """已是百分数的值 → 文本；``None`` 显示「暂无」。"""
    if value is None:
        return "暂无"
    number = float(value)
    sign = "+" if signed and number > 0 else ""
    return f"{sign}{number:.2f}%"


def _structure_text(item: dict) -> str:
    """结构证据：建仓日前最近一条买卖点。"""
    kl_type = str(item.get("kl_type") or "未知级别")
    bsp_type = str(item.get("bsp_type") or "未知类型")
    is_buy = item.get("is_buy")
    if is_buy is True:
        direction = "买入"
    elif is_buy is False:
        direction = "卖出"
    else:
        # 缺失不能当成卖出（会把方向讲反）；显式标注未知。
        direction = "方向未知"
    text = f"{kl_type} {bsp_type}（{direction}）"
    if item.get("bsp_date"):
        text += f"，买卖点日期 {item['bsp_date']}"
    if item.get("price") is not None:
        text += f"，价格 {float(item['price']):.2f}"
    if item.get("ladder"):
        text += f"，阶梯 {item['ladder']}"
    if item.get("entry_point"):
        text += "，介入点成立"
    return text


def _money_flow_text(item: dict) -> str:
    """资金流证据：建仓日当天的日截面。"""
    parts: list[str] = []
    if item.get("main_net") is not None:
        parts.append(f"主力净流入 {_fmt_amount(item['main_net'])}")
    if item.get("main_net_ratio") is not None:
        parts.append(f"占成交额 {_fmt_ratio(item['main_net_ratio'])}")
    if item.get("retail_net") is not None:
        parts.append(f"散户净流入 {_fmt_amount(item['retail_net'])}")
    if item.get("consecutive_days") is not None:
        parts.append(f"主力连续净流入 {item['consecutive_days']} 天")
    return "，".join(parts)


def _sector_text(item: dict) -> str:
    """板块证据：建仓日当天该股所属板块截面。"""
    lines: list[str] = []
    for sector in item.get("items") or []:
        name = str(sector.get("sector_name") or sector.get("sector_code") or "")
        if not name:
            continue
        detail = name
        if sector.get("change_pct") is not None:
            detail += f"（涨跌幅 {_fmt_pct(sector['change_pct'], signed=True)}"
            if sector.get("net_inflow") is not None:
                detail += f"，净流入 {_fmt_amount(sector['net_inflow'])}"
            detail += "）"
        elif sector.get("net_inflow") is not None:
            detail += f"（净流入 {_fmt_amount(sector['net_inflow'])}）"
        lines.append(detail)
    return "；".join(lines)


def _sentiment_text(item: dict) -> str:
    """情绪证据：不晚于建仓日的最近一条情绪判定。"""
    text = str(item.get("verdict") or "")
    if not text:
        return ""
    detail = text
    extras: list[str] = []
    if item.get("score") is not None:
        extras.append(f"分 {item['score']}")
    if item.get("qual"):
        extras.append(str(item["qual"]))
    if extras:
        detail += f"（{'，'.join(extras)}）"
    if item.get("trade_date"):
        detail += f"，判定日 {item['trade_date']}"
    return detail


def _history_text(item: dict) -> str:
    """历史胜率证据（与 ``query_signal_outcome`` 同源）。"""
    kind = str(item.get("kind") or "")
    horizon = item.get("horizon")
    samples = item.get("samples")
    known = item.get("with_return")
    if samples is None:
        return ""
    head = f"{kind} 类 T+{horizon} 历史样本 {samples}"
    if known is not None:
        head += f"（已评估 {known}）"
    parts = [
        head,
        f"胜率 {_fmt_ratio(item.get('win_rate'))}",
        f"平均收益 {_fmt_pct(item.get('avg_return_pct'), signed=True)}",
        f"平均超额 {_fmt_pct(item.get('avg_excess_pct'), signed=True)}",
        "统计截至当前（含建仓日之后样本，仅作背景，不作为当时即可知的证据）",
    ]
    return "，".join(parts)


def _evidence_lines(evidence: dict) -> list[str]:
    """把 ``collect_entry_evidence`` 的结果渲染为 prompt 证据块。

    每项缺失都显式写「当时无该数据」——绝不渲染当前值。
    """
    day = str(evidence.get("trade_date") or "未知")
    lines = [
        "",
        f"建仓时点证据（按监控开始日 {day} 对应的交易日读取，仅用于解释本笔交易）：",
    ]

    structure = evidence.get("structure")
    lines.append(
        "- 结构："
        + (_structure_text(structure) if structure else _EVIDENCE_MISSING_TEXT)
    )

    money_flow = evidence.get("money_flow")
    money_text = _money_flow_text(money_flow) if money_flow else ""
    lines.append("- 资金流：" + (money_text or _EVIDENCE_MISSING_TEXT))

    sector = evidence.get("sector")
    sector_text = _sector_text(sector) if sector else ""
    # 板块归属来自当前 sector_map（无历史归属表）：显式标注，避免被当成建仓时点分类。
    lines.append(
        "- 板块（按当前板块归属匹配，非建仓时点分类）："
        + (sector_text or _EVIDENCE_MISSING_TEXT)
    )

    sentiment = evidence.get("sentiment")
    sentiment_text = _sentiment_text(sentiment) if sentiment else ""
    lines.append("- 情绪：" + (sentiment_text or _EVIDENCE_MISSING_TEXT))

    history = evidence.get("history")
    history_text = _history_text(history) if history else ""
    lines.append("- 历史胜率：" + (history_text or _EVIDENCE_MISSING_TEXT))

    lines += [
        f"- 免责：{DISCLAIMER}",
        "",
        "说明：标注「当时无该数据」的项表示该交易日无数据，不得用当前行情或其他时点",
        "的数据替代，也不得编造；证据中的数字只能原样引用，不得外推。",
    ]
    return lines


def build_attribution_prompt(monitor: dict, news=None, evidence=None) -> str:
    """组装归因 prompt：标的信息 + 交易结果（monitor 为 monitor_store.get_monitor 结果）。

    ``news`` 非空时追加「近期公告与新闻」，明确标注仅作解释证据、不改变结构判断。
    ``evidence`` 为 :func:`WebAPI.attribution_evidence.collect_entry_evidence` 的结果；
    **不传/``None`` 时不渲染证据块，输出与旧版逐字一致**。传了证据时，缺失项显式
    写「当时无该数据」，不得用当前值冒充。
    """
    lines = [
        "请对以下监控完成的交易标的做归因分析：",
        f"- 标的代码：{monitor.get('code', '')}",
        f"- 标的名称：{monitor.get('name', '')}",
        f"- K线级别：{monitor.get('kl_type', '')}",
        f"- 建仓价格：{monitor.get('entry_price', '')}",
        f"- 平仓价格：{monitor.get('sold_price', '')}",
        f"- 最终盈利（%）：{monitor.get('pnl_pct', '')}",
        f"- 监控开始时间：{monitor.get('monitor_start_time', '')}",
        f"- 平仓时间：{monitor.get('sold_at', '')}",
        "",
        "注意：最终盈利低于 5%，请按输出协议给出归因结论。",
    ]
    if evidence is not None:
        lines += _evidence_lines(evidence)
    news_lines = _news_lines(news)
    if news_lines:
        lines += [
            "",
            "近期公告与新闻（仅作解释证据，不改变结构判断）：",
            *news_lines,
        ]
    return "\n".join(lines)
