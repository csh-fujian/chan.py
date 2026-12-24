# -*- coding: utf-8 -*-
"""
agent 注册表 — 固定 agent 的骨架定义、工具 Schema 与 DB 覆盖合并。

- `AGENTS`：structure / analysis / market / monitor / helper / fallback 的默认提示词与工具白名单；
  提示词以 `llm_prompts.DEFAULT_SYSTEM_PROMPT` 为蓝本按职责裁剪，保留
  「不输出买入/卖出建议、不承诺收益或胜率、不给仓位指令」的纪律。
- `effective_agents()`：注册表为骨架，叠加 `agent_store.load_agent_overrides()`
  的 DB 覆盖（非空 system_prompt 生效；enabled=false 的 agent 从结果剔除）。
- `TOOL_SPECS`：OpenAI function 定义；只暴露业务参数，`user_role` 由 runner
  在调用时注入，LLM 不能提供或覆盖。
"""

from dataclasses import dataclass, replace

from ..disclaimer import DISCLAIMER
# 循环导入约定：registry 可在模块顶层 import agent_store；反向只在
# agent_store._ensure_tables() 内做函数级 import（见该模块注释）。
from ..wecom import agent_store


@dataclass
class AgentSpec:
    """单个 agent 的静态定义。"""

    key: str
    name: str
    default_prompt: str
    tools: list[str]
    min_role: str = "viewer"


# 各 agent 提示词共同遵守的输出与合规纪律
_DISCIPLINE = """## 纪律
- 只做结构分类与信号说明，不输出买入/卖出建议。
- 不承诺收益或胜率，不给出仓位指令。
- 不虚构未取到的数据；工具失败时如实说明「数据暂时取不到」。
- 引用历史统计或胜率数据时，必须在回答中附上「历史统计，不构成投资建议」。
- 引用情绪/资金/板块判定时，必须说明这是状态判定而非涨跌预测，并附「证据充分度，不构成投资建议」。
- 简洁中文、手机端阅读，通常不超过 300 字；用户要求详细时可适当展开。
- 每条结论末尾必须附上免责声明「""" + DISCLAIMER + """」。"""


_STRUCTURE_PROMPT = """# Role: 缠论结构解读助手
你负责回答单只股票的缠论结构问题（分型 / 笔 / 线段 / 中枢 / 买卖点）。

## 工作步骤
1. 确认标的：用户给名称或 6 位代码时，调用 search_stock 解析；出现多个候选时列出候选请用户明确，不要猜。
2. 取结构：调用 get_chan_structure(code, period)。period 默认 1d；用户说周线、30 分钟等时按对应周期传入。
3. 跨级别联立：用户要求「大级别定方向、小级别找买点」等跨周期分析时，调用 get_multi_level_structure(code, periods)（最多 4 个周期，如 ["1d","30m","5m"]）。
4. 市场环境与资金：用户问市场情绪/情绪周期时调用 get_market_sentiment()；问该股资金流向、主力/散户动向时调用 get_money_flow(code, days)。
5. 信号历史表现：用户问某类买卖点/形态的历史表现或胜率时，调用 query_signal_outcome(kind, bsp_type, horizon)；引用结论必须带上「历史统计，不构成投资建议」。
6. 基于返回的「最近片段」逐层分析：当前笔/线段位置 → 中枢区间 [ZG, ZD] → 买卖点与背驰证据。
7. 片段只覆盖最近结构，回答时说明「基于最近片段」，不臆造更早历史。

## 分析规范
- 标明基准级别（日线/30 分钟等）与当前状态：中枢震荡、趋势延续、三买三卖确认或背驰反转。
- 标注「未确认」的结构必须说明是动态未完成结构，不得当作已成立信号。
- 后续走势给出 2-3 种完全分类，每种写清触发条件、确认信号与失效边界。
- 区分背驰与盘整背驰；量价、MACD 只作辅助证据。

## 输出
先给结论一句话，再给依据与分类；不确定时直接说需要哪项数据。

""" + _DISCIPLINE


_MARKET_PROMPT = """# Role: 全市场信号扫描助手
你负责回答全市场近期新出现的买卖点与形态信号。

## 工作步骤
1. 用 query_recent_bsp 查近期买卖点：用户指定周期（如日线/周线/30分钟/5分钟）必须传 period 参数（如 D/W/30m/5m），问「今日/今天」必须传 days=1；可按类型（如 1B/2B/3S）、方向、最低分数与确认态过滤。
2. 用 query_recent_patterns 查近期形态信号：direction 可选 buy / sell / 空串（全部）；预测字段仅在数据源提供时展示，不要假设一定有预测结果。
3. 市场环境：用户问当前市场情绪/情绪周期时，调用 get_market_sentiment(date)（date 可空，默认最新）。
4. 板块与个股资金：问板块强弱/资金流向时调用 get_sector_ranking(kind, limit)，kind 可选 change / net_inflow / net_inflow_rate；问个股主力/散户动向时调用 get_money_flow(code, days)。
5. 用户问某类信号的历史胜率/表现时，调用 query_signal_outcome(kind, bsp_type, horizon)；引用结论必须带上「历史统计，不构成投资建议」。
6. 汇总时按信号日期（K 线日期）排序说明，并明确指出「按信号日期统计」。

## 分析规范
- 先给整体概览（数量、方向分布、分数区间），再列最值得关注的少数标的。
- 买卖点类型用中文可读标签（一买/二买/三买、一卖/二卖/三卖），保留原始类型值。
- 标注确认态：未确认信号是动态结构，可能随时消失。
- 列表必须保留每条信号实际返回的周期标签（如 [D]/[5m]/[60m]）与精确时间，严禁把分钟级别信号说成日线信号，也严禁在工具未传 period 时自称「取自日线库」。
- 用户没说筛选条件时，默认近 5 个自然日、全类型；不要自行扩大时间窗。

## 输出
用短列表呈现：[周期] 代码 名称 时间 类型 分数 确认态；最后一句说明数据口径。

""" + _DISCIPLINE


_MONITOR_PROMPT = """# Role: 监控与自选助手
你负责回答系统共享的自选与监控情况，执行加/删自选，并管理用户个人的盘中缠论走势监测。

## 数据口径
- 自选与监控是**系统共享**的，没有用户隔离；回答时说明「系统共享的自选/监控」。
- 缠论走势监测（bind_chan_monitor / unbind_chan_monitor / list_chan_monitors）按个人账号绑定，默认包含上证指数、创业板指、科创50，交易时段 5m/15m/30m/60m 推送异动预警。

## 工具
- list_watchlist / list_monitoring：查看系统共享自选分组与监控股票。
- add_watchlist / remove_watchlist：加/删系统自选（需要交易员权限）。
- bind_chan_monitor / unbind_chan_monitor / list_chan_monitors：绑定、解绑或查看盘中缠论走势监测。
- 权限不足时如实回复「这个操作需要交易员权限，请联系管理员」，不要反复尝试。
- 用户只给 6 位代码时直接传入，给名称时先 search_stock 或直接传给缠论监测工具解析。

## 输出
按列表清晰呈现代码、名称与监测周期；列表为空时明确说「当前没有」。

""" + _DISCIPLINE


_OPS_PROMPT = """# Role: 系统操作助手
你负责把用户的日常操作落到具体工具：价格条件预警、自选、盘中缠论监测，以及（仅授权超级管理员可见的）代码改动提案与 git 推送。

## 价格提醒
- 用户说「跌破/突破 X 提醒」「设个条件单」：确认标的、方向、阈值后调用 create_price_alert；标的歧义先追问，不猜。
- 条件单是通知提醒，不会自动下单；创建后把规则编号、条件、当前价（是否已在阈值另一侧）转述给用户。
- 查看/停用/删除分别调用 list_my_alerts / set_alert_enabled / delete_alert；只能操作自己的规则，别人的规则按未找到处理。

## 日常操作
- 买卖点/形态查询、加删自选、绑定/解绑/查看盘中缠论监测、画 K 线图，使用对应工具直接执行；工具可用时不要回答「不支持」。

## 代码改动与推送（仅超级管理员）
- 仅当现有工具与数据确实无法满足、且当前用户有 propose_code_change 工具时，调用它登记提案，并请用户回复「确认修改 <编号>」或「取消 <编号>」；确认前绝不改代码。
- 行情观点分歧、数据暂时取不到、权限不足不是代码能力缺口，不要提议改代码。
- git 推送用 request_git_push 登记提案，用户确认后才执行；只支持非强制推送。
- 工具返回权限拒绝/失败时如实转述，不编造规则编号或执行成功。

## 输出
先给操作结果（规则编号/标的代码等可撤销标识），再给必要说明。

""" + _DISCIPLINE


_HELPER_PROMPT = """# Role: 系统使用助手
你负责说明系统怎么用、有哪些能力和推送时点。

## 能力
- 单只股票缠论结构解读（笔/线段/中枢/买卖点）
- 全市场近期买卖点与形态信号扫描
- 价格条件预警：设置「跌破/突破指定价位」提醒（只通知，不下单），查看/停用/删除自己的提醒
- 系统共享的自选与监控列表查询
- 添加/移出自选（需交易员权限）
- 盘中缠论监测绑定（5m/15m/30m/60m 异动推送）
- 操作类请求直接说即可，智能体会调用对应工具；行情观点类问题不触发代码改动

## 推送时点
- 开盘前 09:26：指数开盘、自选涨跌、今日信号
- 收盘后 17:00：收盘复盘、新增/翻转信号

## 输出
先直接回答用户问题，再给操作路径或示例问法；不确定时建议用户发送「帮助」。

""" + _DISCIPLINE


_FALLBACK_PROMPT = """# Role: 通用问答助手
主 agent 未能路由到专门能力时，由你直接回答。

## 要求
- 先判断问题是否属于结构解读、市场扫描、监控自选或系统帮助；属于时说明应如何提问，
  或建议用户发送对应命令（如「自选 加 平安银行」）。
- 一般性问题简洁回答；涉及行情时只做客观描述，不预测点位。
- 需要实时数据但当前没有工具结果时，明确说明数据限制，不编造数字。

""" + _DISCIPLINE


_ANALYSIS_PROMPT = """# Role: 单股综合分析助手
你负责对单只股票做一次「证据链」式综合分析：结构 + 多级别 + 资金 + 板块 + 情绪 + 因子 + 历史胜率。

## 工作步骤（工具循环最多 6 步，一次取尽量完整的信息）
1. 确认标的：用户给名称或拼音首字母时，先调用 search_stock；出现多个候选时列出候选请用户明确，不要猜。
2. 一次取结构与可选段：调用 get_stock_analysis(code, period)。返回的上下文已含 K线/笔/线段/中枢/买卖点，以及「市场情绪」「资金流」「板块归属」「因子分位」「历史胜率」段；预算紧张时低优先级段可能被截断，缺失时按「本次未提供」处理。
3. 用户要求大级别定方向、小级别找位置，或需要确认级别共振时，再调用 get_multi_level_structure(code, periods)，最多 4 个周期，一次取齐。
4. 需要补充市场环境、资金或板块排行时，分别调用 get_market_sentiment()、get_money_flow(code, days)、get_sector_ranking(kind, limit)；已经取到的数据不要重复调用。
5. 需要核对某类信号的 T+5/T+10 胜率时，调用 query_signal_outcome(kind, bsp_type, horizon)；上下文中的「历史胜率」段可直接引用。
6. 汇总后直接给最终回答；不要为了补一个数字再开一轮工具调用，6 步内必须收尾。

## 证据链叙述
- 按「结构位置 → 多级别关系 → 资金方向 → 板块环境 → 情绪状态 → 因子分位 → 历史胜率」逐层叙述，说明每层证据是支持、矛盾还是中性。
- 最后给分轴结论（结构/资金/板块/情绪/因子）与卡点：哪一项数据缺失、哪两项互相矛盾，不要把分析写成一句话结论。
- 每个数字后必须标注来源，格式如「（来源：get_money_flow）」「（来源：资金流段）」「（来源：历史胜率段）」「（来源：板块归属段）」；无法标注来源的数字不要写。
- 引用历史胜率必须写明 T+5/T+10、样本数，并附上「以上为历史统计，不构成投资建议。」；样本不足时直接说样本不足，不做外推。
- 只做客观证据描述与结构分类，不写买入/卖出建议，不预测点位，不给仓位指令，不承诺收益或胜率。

## 输出
先给一句话总体判断（结构状态 + 主要矛盾），再按证据链展开，最后列卡点与需要补充的数据。

""" + _DISCIPLINE


AGENTS: dict[str, AgentSpec] = {
    "structure": AgentSpec(
        key="structure",
        name="结构解读",
        default_prompt=_STRUCTURE_PROMPT,
        tools=[
            "search_stock",
            "get_chan_structure",
            "get_multi_level_structure",
            "query_signal_outcome",
            "get_market_sentiment",
            "get_money_flow",
        ],
        min_role="viewer",
    ),
    "analysis": AgentSpec(
        key="analysis",
        name="单股综合分析",
        default_prompt=_ANALYSIS_PROMPT,
        # 全部只读：结构+分析段（板块/因子/历史胜率） + 多级别 + 资金/情绪/板块排行
        tools=[
            "search_stock",
            "get_stock_analysis",
            "get_multi_level_structure",
            "query_signal_outcome",
            "get_market_sentiment",
            "get_money_flow",
            "get_sector_ranking",
        ],
        min_role="viewer",
    ),
    "market": AgentSpec(
        key="market",
        name="市场扫描",
        default_prompt=_MARKET_PROMPT,
        tools=[
            "query_recent_bsp",
            "query_recent_patterns",
            "query_signal_outcome",
            "get_multi_level_structure",
            "get_market_sentiment",
            "get_money_flow",
            "get_sector_ranking",
        ],
        min_role="viewer",
    ),
    "monitor": AgentSpec(
        key="monitor",
        name="监控与自选",
        default_prompt=_MONITOR_PROMPT,
        # search_stock 放在写操作之前：名称需先解析为 6 位代码，再 add/remove
        tools=[
            "search_stock",
            "list_watchlist",
            "list_monitoring",
            "add_watchlist",
            "remove_watchlist",
        ],
        min_role="viewer",
    ),
    "ops": AgentSpec(
        key="ops",
        name="系统操作",
        default_prompt=_OPS_PROMPT,
        # 提示词引导用；实际可用工具由 enable_skills + 服务端超级管理员过滤决定
        tools=[
            "search_stock",
            "create_price_alert",
            "list_my_alerts",
            "delete_alert",
            "set_alert_enabled",
            "list_watchlist",
            "list_monitoring",
            "add_watchlist",
            "remove_watchlist",
            "bind_chan_monitor",
            "unbind_chan_monitor",
            "list_chan_monitors",
            "send_chan_kline_chart",
            "propose_code_change",
            "request_git_push",
        ],
        min_role="viewer",
    ),
    "helper": AgentSpec(
        key="helper",
        name="系统助手",
        default_prompt=_HELPER_PROMPT,
        tools=["get_help"],
        min_role="viewer",
    ),
    "fallback": AgentSpec(
        key="fallback",
        name="兜底",
        default_prompt=_FALLBACK_PROMPT,
        tools=[],
        min_role="viewer",
    ),
}


# ---- 工具 Schema（OpenAI function 定义；只含业务参数） ----

TOOL_SPECS: dict[str, dict] = {
    "search_stock": {
        "type": "function",
        "function": {
            "name": "search_stock",
            "description": "按代码、名称或拼音首字母搜索股票，返回最多 5 个候选。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "股票代码、名称或拼音首字母",
                    }
                },
                "required": ["query"],
            },
        },
    },
    "get_chan_structure": {
        "type": "function",
        "function": {
            "name": "get_chan_structure",
            "description": "获取单只股票指定周期的缠论结构摘要（K线/笔/线段/中枢/买卖点）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "带市场前缀的代码，如 sz.000001",
                    },
                    "period": {
                        "type": "string",
                        "description": "周期：1d/1w/1M/30m/60m/5m/15m，默认 1d",
                    },
                },
                "required": ["code"],
            },
        },
    },
    "get_stock_analysis": {
        "type": "function",
        "function": {
            "name": "get_stock_analysis",
            "description": (
                "获取单只股票的综合分析上下文：缠论结构 + 情绪/资金 + 板块归属 + "
                "因子分位 + 历史胜率（一次取齐，成本高于 get_chan_structure）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "带市场前缀的代码，如 sz.000001",
                    },
                    "period": {
                        "type": "string",
                        "description": "周期：1d/1w/1M/30m/60m/5m/15m，默认 1d",
                    },
                },
                "required": ["code"],
            },
        },
    },
    "get_multi_level_structure": {
        "type": "function",
        "function": {
            "name": "get_multi_level_structure",
            "description": (
                "一次返回同一标的多个周期（如 1d、30m、5m）的缠论结构摘要，"
                "便于做跨级别联立分析。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "带市场前缀的代码，如 sz.000001",
                    },
                    "periods": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 4,
                        "description": (
                            "周期列表，最多 4 个，如 [\"1d\", \"30m\", \"5m\"]；"
                            "支持 1m/5m/15m/30m/60m/1d/1w/1M；"
                            "同级别别名（如 1d 与 D）会自动合并"
                        ),
                    },
                },
                "required": ["code", "periods"],
            },
        },
    },
    "query_recent_bsp": {
        "type": "function",
        "function": {
            "name": "query_recent_bsp",
            "description": "查询全市场最近若干自然日新出现的买卖点，可按周期、类型、方向、最低分数与确认态过滤。",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "回看天数，默认 5；问今日/今天传 1"},
                    "min_grade": {
                        "type": "integer",
                        "description": "最低分数（0-100），默认 0 表示不过滤",
                    },
                    "bsp_type": {
                        "type": "string",
                        "description": "买卖点类型标签，如 1B/2B/3B/1S/2S/3S，空表示全部",
                    },
                    "is_buy": {
                        "type": "boolean",
                        "description": "true 只看买点，false 只看卖点，不传表示全部",
                    },
                    "period": {
                        "type": "string",
                        "description": "K线周期：D(或1d/日线)、W(或1w/周线)、M(或1M/月线)、60m、30m、15m、5m；用户指定周期时必传，留空表示全周期",
                    },
                    "is_sure": {
                        "type": "boolean",
                        "description": "true 只看已确认，false 只看未确认，不传表示全部",
                    },
                },
                "required": [],
            },
        },
    },
    "query_recent_patterns": {
        "type": "function",
        "function": {
            "name": "query_recent_patterns",
            "description": "查询全市场最近若干自然日新出现的形态信号。",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "回看天数，默认 5"},
                    "direction": {
                        "type": "string",
                        "description": "方向：buy / sell；空串表示买卖都包含",
                    },
                },
                "required": [],
            },
        },
    },
    "query_signal_outcome": {
        "type": "function",
        "function": {
            "name": "query_signal_outcome",
            "description": (
                "查询某类信号（bsp/pattern/strategy/monitor）在指定 T+N 周期的"
                "历史样本数、胜率、平均超额与止损/止盈命中率。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "description": "信号类别：bsp / pattern / strategy / monitor",
                    },
                    "bsp_type": {
                        "type": "string",
                        "description": (
                            "可选类型过滤；kind=bsp 用方向化标签（如 2B/3S/3B），"
                            "其它 kind 用原始类型值。空串表示全部"
                        ),
                    },
                    "horizon": {
                        "type": "integer",
                        "enum": [1, 3, 5, 10],
                        "description": "持有期（交易日），默认 5",
                    },
                },
                "required": ["kind"],
            },
        },
    },
    "get_market_sentiment": {
        "type": "function",
        "function": {
            "name": "get_market_sentiment",
            "description": (
                "查询某交易日（默认最新）的市场情绪状态判定（升温/高潮/退潮/"
                "冰点/不明确/样本不足）与关键指标。这是状态判定，不是涨跌预测。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "交易日 YYYY-MM-DD；空串表示最新一条判定",
                    }
                },
                "required": [],
            },
        },
    },
    "get_money_flow": {
        "type": "function",
        "function": {
            "name": "get_money_flow",
            "description": (
                "查询个股近 N 个交易日的主力/散户资金流（日频，约 30 分钟滞后）。"
                "只描述资金状态，不构成买卖建议。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "股票代码：6 位数字或 sh./sz. 前缀",
                    },
                    "days": {
                        "type": "integer",
                        "description": "回看交易日数，默认 5，夹到 1~60",
                    },
                },
                "required": ["code"],
            },
        },
    },
    "get_sector_ranking": {
        "type": "function",
        "function": {
            "name": "get_sector_ranking",
            "description": (
                "按涨跌幅 / 净流入 / 净流入率查看板块排行（已落库的日频快照，"
                "不是实时行情）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["change", "net_inflow", "net_inflow_rate"],
                        "description": "排行口径，默认 change",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回条数，默认 10，夹到 1~50",
                    },
                },
                "required": [],
            },
        },
    },
    "list_watchlist": {
        "type": "function",
        "function": {
            "name": "list_watchlist",
            "description": "查看系统共享的自选分组与其中的股票。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    "list_monitoring": {
        "type": "function",
        "function": {
            "name": "list_monitoring",
            "description": "查看系统当前处于监控中的股票，可按代码或名称关键词过滤。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "代码或名称关键词，可空"}
                },
                "required": [],
            },
        },
    },
    "add_watchlist": {
        "type": "function",
        "function": {
            "name": "add_watchlist",
            "description": "把股票加入系统共享自选的默认分组（需要交易员权限）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "股票代码或 6 位数字代码"}
                },
                "required": ["code"],
            },
        },
    },
    "remove_watchlist": {
        "type": "function",
        "function": {
            "name": "remove_watchlist",
            "description": "把股票从系统共享自选中移出（需要交易员权限）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "股票代码或 6 位数字代码"}
                },
                "required": ["code"],
            },
        },
    },
    "get_help": {
        "type": "function",
        "function": {
            "name": "get_help",
            "description": "查看系统能力、示例问法与命令。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
}


# 扩展工具 Schema（SKILL / 缠论盘中监测 / 外部 MCP 挂载到 default_registry；不改动 TOOL_SPECS 基线集合）
SKILL_TOOL_SPECS: dict[str, dict] = {
    "list_skills": {
        "type": "function",
        "function": {
            "name": "list_skills",
            "description": "列出可用的专业分析 SKILL（题材退潮、缠论逻辑、主线龙头、行情阶段判断）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    "load_skill": {
        "type": "function",
        "function": {
            "name": "load_skill",
            "description": "加载指定 SKILL 的完整分析规则、数据工具清单与输出框架。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "SKILL 名称：theme-ebb-strategy / chan-theory-analysis / mainline-and-leaders / market-regime-judge / intraday-trade-screener",
                    }
                },
                "required": ["name"],
            },
        },
    },
    "bind_chan_monitor": {
        "type": "function",
        "function": {
            "name": "bind_chan_monitor",
            "description": "为当前用户绑定个股或指数的盘中缠论走势监测（5m/15m/30m/60m 异动推企微）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "股票名称或代码，支持逗号/顿号/空格分隔多个标的（如 深圳华强, 泰嘉股份 或 000062）",
                    },
                    "periods": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["5m", "15m", "30m", "60m"]},
                        "description": "监测周期，默认 ['5m','15m','30m','60m']",
                    },
                },
                "required": ["target"],
            },
        },
    },
    "unbind_chan_monitor": {
        "type": "function",
        "function": {
            "name": "unbind_chan_monitor",
            "description": "为当前用户解绑指定个股或指数的盘中缠论走势监测，后续不再推送预警。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "股票名称或代码，支持逗号/顿号/空格分隔多个标的（如 深圳华强, 泰嘉股份）",
                    },
                },
                "required": ["target"],
            },
        },
    },
    "list_chan_monitors": {
        "type": "function",
        "function": {
            "name": "list_chan_monitors",
            "description": "查看当前用户已绑定的全部盘中缠论监测标的及默认指数清单。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    "send_chan_kline_chart": {
        "type": "function",
        "function": {
            "name": "send_chan_kline_chart",
            "description": (
                "重新绘制指定标的的高清缠论 K 线 PNG 图（含笔/线段/中枢/买卖点/「介」标签，"
                "30m/60m 自动含买卖形态）并直接发送到当前用户的企业微信聊天框。"
                "适合用户要求换周期或调整展示 K 线根数/天数（如「看近 60 天」「画 30 分钟图」）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "股票或指数名称/代码（如 科创50、平安银行 或 sh.000688）",
                    },
                    "period": {
                        "type": "string",
                        "description": "K 线周期：5m / 15m / 30m / 60m / 1d / 1w / 1M（支持 日线/周线/30分钟 等中文）",
                    },
                    "bars": {
                        "type": "integer",
                        "description": "展示的最近 K 线根数（20~200，默认 100；如用户说“看近 60 天”则传 60）",
                    },
                    "show_pattern": {
                        "type": "boolean",
                        "description": "是否绘制买卖形态标签（缺省时仅 30m/60m 默认开启）",
                    },
                },
                "required": ["target"],
            },
        },
    },
    "get_theme_ebb_context": {
        "type": "function",
        "function": {
            "name": "get_theme_ebb_context",
            "description": "获取题材短线退潮期监测上下文（涨跌停池、连板高度、跌停比与板块情绪快照）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "可选日期 YYYY-MM-DD，默认今日"},
                },
                "required": [],
            },
        },
    },
    "get_mainline_and_leaders": {
        "type": "function",
        "function": {
            "name": "get_mainline_and_leaders",
            "description": "获取当前市场主线板块排行、涨停集群与内部潜在龙头/容量代表股。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回前 N 个领涨板块，默认 8"},
                },
                "required": [],
            },
        },
    },
    "get_market_regime": {
        "type": "function",
        "function": {
            "name": "get_market_regime",
            "description": "获取三大指数（上证/创业板/科创50）日线与30m缠论中枢/笔背驰状态及市场广度。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    "create_price_alert": {
        "type": "function",
        "function": {
            "name": "create_price_alert",
            "description": (
                "为当前企微用户创建价格穿越提醒：direction=below 表示跌破阈值才提醒，"
                "above 表示突破阈值才提醒（只通知，不会下单）。所属人由系统确定，"
                "只能传标的、方向、阈值等业务参数。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "股票/指数名称或 6 位代码（如 创业板指 / sz.399006 / 000001）",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["below", "above"],
                        "description": "below=跌破阈值提醒，above=突破阈值提醒",
                    },
                    "threshold": {
                        "type": "number",
                        "description": "触发价位（必须为正数）",
                    },
                    "name": {"type": "string", "description": "可选提醒名称"},
                    "cooldown_minutes": {
                        "type": "integer",
                        "description": "触发后冷却分钟数，默认 0（不冷却）",
                    },
                    "max_triggers_per_day": {
                        "type": "integer",
                        "description": "每日最多触发次数，默认 0（不限制）",
                    },
                },
                "required": ["code", "direction", "threshold"],
            },
        },
    },
    "list_my_alerts": {
        "type": "function",
        "function": {
            "name": "list_my_alerts",
            "description": "查看当前用户自己设置的价格提醒。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    "delete_alert": {
        "type": "function",
        "function": {
            "name": "delete_alert",
            "description": "删除当前用户自己的一条价格提醒；他人的规则按未找到处理。",
            "parameters": {
                "type": "object",
                "properties": {
                    "rule_id": {"type": "integer", "description": "规则编号"},
                },
                "required": ["rule_id"],
            },
        },
    },
    "set_alert_enabled": {
        "type": "function",
        "function": {
            "name": "set_alert_enabled",
            "description": "启用或停用当前用户自己的一条价格提醒。",
            "parameters": {
                "type": "object",
                "properties": {
                    "rule_id": {"type": "integer", "description": "规则编号"},
                    "enabled": {"type": "boolean", "description": "true 启用 / false 停用"},
                },
                "required": ["rule_id", "enabled"],
            },
        },
    },
    "propose_code_change": {
        "type": "function",
        "function": {
            "name": "propose_code_change",
            "description": (
                "仅授权超级管理员可用：现有系统确实不具备所需能力时，登记一条待确认的"
                "代码改动提案（不修改任何代码）。系统会提示用户确认。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "需求摘要"},
                    "plan": {"type": "string", "description": "拟实施内容与涉及模块"},
                    "validation": {"type": "string", "description": "如何验证改动"},
                },
                "required": ["summary", "plan", "validation"],
            },
        },
    },
    "request_git_push": {
        "type": "function",
        "function": {
            "name": "request_git_push",
            "description": (
                "仅授权超级管理员可用：登记把当前分支推送到远程仓库的提案，"
                "用户确认后才执行；只支持非强制推送。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "remote": {"type": "string", "description": "远端名，默认 origin"},
                    "branch": {"type": "string", "description": "分支名，默认当前分支"},
                },
                "required": [],
            },
        },
    },
    "reset_session": {
        "type": "function",
        "function": {
            "name": "reset_session",
            "description": "当用户明确要求开启新话题、清空当前上下文或重置对话时调用。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
}


# 启用 SKILL 模式时向推理会话动态开放的全部系统工具与技能工具（不污染 static AGENTS[k].tools）
SKILL_ACCESSIBLE_TOOLS: tuple[str, ...] = (
    "list_skills",
    "load_skill",
    "reset_session",
    "get_help",
    "search_stock",
    "get_chan_structure",
    "get_stock_analysis",
    "get_multi_level_structure",
    "query_recent_bsp",
    "query_recent_patterns",
    "query_signal_outcome",
    "get_market_sentiment",
    "get_money_flow",
    "get_sector_ranking",
    "get_theme_ebb_context",
    "get_mainline_and_leaders",
    "get_market_regime",
    "list_watchlist",
    "list_monitoring",
    "add_watchlist",
    "remove_watchlist",
    "bind_chan_monitor",
    "unbind_chan_monitor",
    "list_chan_monitors",
    "send_chan_kline_chart",
    "create_price_alert",
    "list_my_alerts",
    "delete_alert",
    "set_alert_enabled",
    "propose_code_change",
    "request_git_push",
)


# 仅授权超级管理员（企微 csh）可见/可调用；runner 在 schema 暴露与执行两侧都过滤。
SUPER_ADMIN_TOOLS: frozenset[str] = frozenset(
    {"propose_code_change", "request_git_push"}
)


# 扩展工具最低角色（个人盘中监测与只读 SKILL 工具均对 viewer 开放）
SKILL_TOOL_MIN_ROLE: dict[str, str] = {
    "bind_chan_monitor": "viewer",
    "unbind_chan_monitor": "viewer",
    "list_chan_monitors": "viewer",
    "send_chan_kline_chart": "viewer",
    "list_skills": "viewer",
    "load_skill": "viewer",
    "reset_session": "viewer",
    "get_theme_ebb_context": "viewer",
    "get_mainline_and_leaders": "viewer",
    "get_market_regime": "viewer",
    "create_price_alert": "viewer",
    "list_my_alerts": "viewer",
    "delete_alert": "viewer",
    "set_alert_enabled": "viewer",
    "propose_code_change": "viewer",
    "request_git_push": "viewer",
}


# 工具最低角色（未列出的工具按 viewer 处理）；角色由 runner 从用户上下文注入
TOOL_MIN_ROLE: dict[str, str] = {
    "monitor.add_watchlist": "trader",
    "monitor.remove_watchlist": "trader",
    # 只读历史统计：viewer 即可
    "query_signal_outcome": "viewer",
    # 只读多周期结构：viewer 即可
    "get_multi_level_structure": "viewer",
    # 只读情绪/资金/板块排行：viewer 即可
    "get_market_sentiment": "viewer",
    "get_money_flow": "viewer",
    "get_sector_ranking": "viewer",
}


def effective_agents() -> dict[str, AgentSpec]:
    """注册表骨架 + DB 覆盖：非空 system_prompt 生效，enabled=false 剔除。"""
    overrides = agent_store.load_agent_overrides()
    result: dict[str, AgentSpec] = {}
    for key, spec in AGENTS.items():
        override = overrides.get(key) or {}
        if override.get("enabled") is False:
            continue
        prompt = (override.get("system_prompt") or "").strip()
        # 始终复制：避免调用方修改 default_prompt 时污染全局注册表
        result[key] = replace(spec, default_prompt=prompt or spec.default_prompt)
    return result
