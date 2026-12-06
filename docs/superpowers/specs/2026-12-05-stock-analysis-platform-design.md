# 缠论分析平台（chan.py × DSA 融合）总体设计

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-05 |
| 状态 | 已批准（2026-12-05，含 §13 三项决定与新信号判定方案） |
| 上游输入 | 《DSA 与 chan.py 架构对比报告》（2026-12-05 会话产出） |
| 参考实现 | `文件夹记录/第三方股票系统/daily_stock_analysis-76.1K/`（下称 DSA，MIT） |
| 关联设计 | 企微接入设计 `docs/superpowers/specs/2026-12-03-wecom-integration-design.md`（分支 `feat/wecom-integration`，执行中） |

---

## 1. 背景与意图

chan.py 目前是一个**缠论结构终端**：CChan 内核确定性计算分型/笔/线段/中枢/买卖点，配合 68 项配置、买卖点分级、22 类形态、策略引擎、监控归因、问答（LLM）与 RBAC，面向“打开页面、看一只股票”的使用方式。

DSA 是一个**产品化的每日分析管道**：多数据源容错 → 指标计算 → LLM 分析 → 推送/Bot，附带选股、信号 T+N 评估、组合账本、大盘复盘、任务与诊断。它的短板是“缠论”只存在于 Prompt 中，没有确定性结构。

两者合并的意图：**以 chan.py 的确定性内核为主干，把 DSA 中“让信号被看见、被追踪、被评估、被复盘”的产品化能力接进来**，形成一套个人/小团队单机可运行的完整股票分析平台。

用户已确认的三项决策（本文以此为前提，不再讨论）：

1. 范围：**B 全功能平台**（通知预警、信号闭环、选股、数据韧性、组合、复盘、多市场、Bot、任务运维/CI）。
2. 部署：**个人/小团队单机**。
3. 合并策略：**chan.py 主干演进为主，仅选择性移植 DSA 的“通知适配器”与“回测评估语义”两块**；其余按 chan.py 风格自研。

---

## 2. 目标 / 非目标 / 反目标

### 2.1 目标

- **G1 信号统一**：买卖点、形态、策略信号、预警、监控归因产生统一的“信号事件”，一处查询、一处推送、一处评估。
- **G2 信号闭环**：每个信号自动回填 T+1/3/5/10 的结果与基准对比，按信号类型/级别/评分分组统计，反馈到推送阈值与选股排序。
- **G3 预警与触达**：用户可配置价格/涨跌幅/量比/均线/MACD/RSI/新买卖点/新形态/监控盈亏类规则；触发后经统一通知层送达站内、企微（机器人或群 Webhook），可扩展飞书/钉钉/邮件。
- **G4 选股**：基于内核产出（新鲜买卖点、待确认形态、活跃策略信号）加硬过滤与排序，输出可一键加入监控/自选。
- **G5 数据韧性**：行情/指数/板块等**业务实时数据**有多源降级、健康度与熔断；K 线入库链路保持现状。
- **G6 证据增强**：公告与新闻作为问答、归因、复盘的解释证据；**绝不参与结构计算与信号生成**。
- **G7 组合与复盘**：手工持仓账本（含 CSV 导入）与每日大盘复盘（指数、广度、涨停池、板块、新闻、LLM 摘要）。
- **G8 多市场**：A 股完整；港股/美股在后期以“行情 + 指数 + 复盘”方式接入。
- **G9 可运维**：任务状态可视化、SSE 进度、一键诊断；关键路径有自动化测试与本地 CI 门禁。

### 2.2 非目标（本期不做）

- 多租户、高可用、分布式部署、K8s。
- 券商/交易所账户直连、自动下单、实盘交易。
- 回测引擎重构（保留现有策略评估，只补“信号结果评估”）。
- 自然语言策略（DSA 的 20 个 YAML 技能）、多 Agent 编排、AlphaSift 的 LLM 分层排序代码移植。
- ETF 双均线轮动、社交情绪（Reddit/X/雪球）、美股期权链、日/韩/台/澳市场。
- 15 个通知渠道全量接入、Electron 桌面端、插件系统、MCP Server。

### 2.3 反目标（明确不做的事）

- **R1 不让 LLM 计算结构**：分型/笔/线段/中枢/买卖点只由 CChan 内核产出。LLM 仅做解释、摘要、排序辅助。
- **R2 不重写内核与现有存储契约**：惰性 DDL、`update-win.sql`/`update-mac.sql`、68 项配置规则、形态三态规则、买卖点分级规则全部沿用。
- **R3 不整包引入 DSA**：不引入其 SQLAlchemy 存储层、pipeline 框架、配置体系。
- **R4 不做超前设计**：不为“将来多机”预留抽象层；单机能跑通优先。

---

## 3. 约束（已核实）

- 运行环境：Windows 10 + Git Bash，Python ≥ 3.11；git 2.9（HTTPS 到 GitHub 已坏，仅 SSH 可用且带宽 ~29 KB/s，**CI 不以 GitHub Actions 为必需项**）。
- 存储：PostgreSQL（结论/业务数据，`PG_DSN`）+ DuckDB（原始 K 线，`DUCKDB_PATH`）。无 PG 时现有功能按既有方式降级。
- 前端：Vue 3 + Vite（`Front/`），API 客户端 `Front/src/api/modules/*`，路由 `Front/src/router/routes.ts`。
- 权限：现有 RBAC（用户/角色/权限，JWT）。
- 工程：**当前无 pytest、无 CI、无 Docker**；测试脚本散落在 `Debug/`。
- 在途工作：企微接入位于 worktree `E:/CodingWork/01csh/chan.py-wecom`（Task 1–10 完成且评审通过，Task 11–13 未做）。主干工作区有一批未提交改动（`ChanAnalyse/ChanConfig.py`、`Front/src/components/chan/*`、`BspView.vue`、`KLineChart.vue` 等 20+ 文件）。
- 许可：DSA 为 MIT（移植须保留版权声明）；AlphaSift 为 Apache-2.0（不移植其代码，仅借鉴流程）。
- 语言：界面与文档为简体中文。

---

## 4. 方案比较与选择

| 方案 | 内容 | 优点 | 缺点 | 结论 |
|---|---|---|---|---|
| A 主干演进 | 全部按 chan.py 风格自研，只借鉴 DSA 的产品思路 | 风格一致、无外部依赖 | 通知渠道与评估语义要重新踩坑 | 否 |
| B 整包引入 | 把 DSA 作为服务嵌入，chan.py 作为其“缠论数据源” | 功能到得快 | 两套存储/配置/调度并存，LLM 主导分析与 R1 冲突 | 否 |
| **C 主干演进 + 选择性移植** | 主体自研；仅移植 DSA 的**通知发送器**（飞书/钉钉/邮件等）与**回测评估语义**（T+N 字段与基准口径） | 风格一致，少踩坑 | 需做适配 | **采用** |

移植范围与方式：
- 通知发送器：从 `src/notification_sender/` 中挑选 `feishu`、`dingtalk`、`email` 的**协议细节**（签名、消息体格式、限流规则），用 requests 重写为 chan.py 风格的 `Notifier` 子类；文件头注明来源与 MIT 许可，并在仓库根新增 `THIRD_PARTY_NOTICES.md`。
- 回测评估语义：参考 `src/core/backtest_engine.py` 的结果字段（T+N 收益、基准对比、方向正确、止损/目标命中）定义 `signal_outcome`，**不引入其引擎代码**。

---

## 5. 目标架构

```
┌──────────────────────────── 前端 Front (Vue 3) ────────────────────────────┐
│ 信号中心 │ 预警中心 │ 选股 │ 持仓 │ 大盘复盘 │ 数据中心 │ 系统(通知/任务/LLM) │
└───────────────────────────────┬────────────────────────────────────────────┘
                                │ REST + SSE
┌───────────────────────────────▼────────────────────────────────────────────┐
│ WebAPI routers: signals alerts notify screener portfolio review news       │
│                data tasks system(+llm usage/doctor)                        │
├────────────────────────────────────────────────────────────────────────────┤
│ 应用服务层                                                                  │
│  SignalService      统一信号事件：适配现有产出 → signal_event               │
│  AlertEngine        规则评估（定时 + 事件驱动）→ alert_trigger              │
│  OutcomeEvaluator   T+N 回填 → signal_outcome；分组统计                    │
│  Notifier           路由 + 渠道 + 投递日志（吸收企微 push_task/push_log）   │
│  ScreenerService    策略注册 → 硬过滤 → 排序 → screening_run/item           │
│  NewsService        公告/新闻采集 → news_item                               │
│  PortfolioService   账户/成交/持仓/现金                                      │
│  ReviewService      每日复盘 → market_review                                 │
│  TaskManager        任务队列/状态/SSE；封装现有后台循环                      │
├────────────────────────────────────────────────────────────────────────────┤
│ 数据面                                                                      │
│  DataSourceManager  业务实时数据多源：行情/指数/板块/涨停池                 │
│  (K 线入库仍走 ChanAnalyse/DataAPI → DuckDB)                                │
│  meta_sync(6 域)  monitor/performance/strategy store  llm_client           │
├────────────────────────────────────────────────────────────────────────────┤
│ 内核层 CChan：分型/笔/线段/中枢/买卖点/形态  ← 任何新模块不得绕过           │
├────────────────────────────────────────────────────────────────────────────┤
│ 存储：PostgreSQL（业务表，惰性 DDL）  DuckDB（K 线）                        │
└────────────────────────────────────────────────────────────────────────────┘
```

模块落点（均在 `WebAPI/` 下，遵循现有命名）：

```
WebAPI/
  signals/        __init__.py  signal_store.py  signal_service.py  adapters.py  outcome.py
  alerts/         __init__.py  alert_store.py  alert_engine.py  indicators.py
  notify/         __init__.py  notifier.py  routes_store.py  channels/
                  (base.py in_app.py wecom_webhook.py wecom_bot.py feishu.py dingtalk.py email.py)
  screening/      __init__.py  screener_store.py  screener.py  strategies.py
  data/           __init__.py  source_manager.py  providers/(tencent.py sina.py akshare_ext.py)
  news/           __init__.py  news_store.py  news_service.py  providers/
  portfolio/      __init__.py  portfolio_store.py  portfolio_service.py  import_csv.py
  review/         __init__.py  review_store.py  review_service.py  breadth.py
  tasks/          __init__.py  task_manager.py  task_store.py
  llm/            usage.py  providers/(openai_compat.py anthropic.py gemini.py)
```

现有企微代码（`WebAPI/wecom/*`、`WebAPI/agents/*`、`push_task`/`push_log`/`push_signal_snapshot` 及其调度/渲染器/Webhook 推送）**保留并纳入** `notify/`：`push_task` 继续承载“定时摘要”类推送，事件类通知走新的 `notify_delivery`；群 Webhook 推送器迁为 `channels/wecom_webhook.py`。

---

## 6. 核心设计决策

### D1 确定性边界
- 结构数据唯一来源是 CChan 及其落库表（买卖点、形态、线段、中枢）。
- LLM 只接收“结构摘要 + 新闻证据”，输出解释/摘要/排序建议；其输出不落回任何结构表。
- 选股核心流程不调用 LLM；可选的“LLM 复评”仅作为排序后的附加列，不影响入选。

### D2 统一信号事件 `signal_event`
- 来源种类 `kind`：`bsp`（买卖点）、`pattern`（形态）、`strategy`（策略引擎）、`alert`（预警触发）、`monitor`（监控归因事件）、`manual`（手工登记）。
- 适配方式：**只读适配**。`adapters.py` 从现有表读取产出并 `UPSERT` 到 `signal_event`，各引擎本身不改写入逻辑（Phase 1 最小侵入）。首次插入即 `first_seen_at`，再次出现只更新 `last_seen_at` 与 `payload`。
- 去重键 `dedup_key`：`{kind}:{code}:{kl_type}:{type}:{time_key}`，唯一索引；同一信号在不同计算批次中保持同一行。
- 生命周期 `status`：`active` → `expired`（超过有效窗口）/`invalidated`（被形态三态判定失败或买卖点消失）/`closed`（手工关闭）。
- 信号携带 `direction`（buy/sell/neutral）、`grade_score`（来自买卖点分级）、`payload JSONB`（来源表主键、特征、止损/目标位）。
- **“新信号”的判定**：`bsp_index` 每次重算都是先删后插、没有创建时间，且盘中轮询与 `--eod` 在独立进程运行，因此不能依赖引擎回调。做法：
  - 适配器在 WebAPI 进程内按 **60 秒**节奏循环执行（UPSERT，幂等），TaskManager 作业结束后也立即执行一次。
  - `signal_event` 自身就是“已见过的信号”的台账：某 `dedup_key` 首次插入即新信号，触发 `signal.new_*` 事件（预警规则、通知路由）；再次出现只更新 `last_seen_at`。
  - **首次启动只回填不通知**：适配器首次运行时，把全部存量信号以 `backfilled = true` 写入，不触发任何预警或推送；此后只有 `backfilled = false` 的插入才算新信号。
  - 验收口径相应为：信号落库后 **≤ 2 分钟**出现在信号中心（盘中按 tick 节奏，日终按入库完成时间），而非“1 分钟内”。
  - 台账里仍为 `active`、但本轮来源表中已不存在的信号，标记为 `invalidated`。
  - **同一位置的信号失效后重新出现不重复通知**（键相同即视为已见过）；只有位置变化才产生新信号。这样避免结构来回抖动时重复推送（用户已确认）。

### D3 预警引擎
- 规则类型（首期）：`price_above`、`price_below`、`pct_change`、`volume_ratio`、`ma_cross`、`macd_cross`、`rsi_threshold`、`bsp_new`（kind=bsp，可限定 type 与最低评分）、`pattern_new`、`monitor_pnl`。
- 评估方式：
  - 行情类规则：盘中按用户设定间隔（默认 5 分钟）用 `DataSourceManager` 实时快照评估；收盘后用 DuckDB 日线评估一次。
  - 信号类规则（`bsp_new`/`pattern_new`/`monitor_pnl`）：**事件驱动**——`SignalService` 写入新事件后同步检查相关规则，不轮询。
- 抑制：每条规则有 `cooldown_minutes`（默认 240）与 `max_triggers_per_day`（默认 3）；触发记录写 `alert_trigger`。
- 触发后动作：写站内通知 + 按通知路由推送。

### D4 通知与触达 `Notifier`
- 抽象：`Notifier.deliver(message, channel, target) -> delivery`；`notify_event(event_type, payload, context)` 按 `notify_route` 分发。
- `notify_route`：`event_type`（如 `alert.triggered`、`signal.new_bsp`、`review.daily`、`task.failed`、`system.data_source_down`）→ 渠道列表 + 最低角色 + 是否启用 + 格式（markdown/text）。
- 渠道（首期）：`in_app`、`wecom_webhook`（沿用企微分支）、`wecom_bot`（企微机器人会话）、`feishu_webhook`、`dingtalk_webhook`、`email`。站内渠道始终启用且不可删除。
- 投递日志 `notify_delivery`：渠道、目标、状态、重试次数、错误摘要、耗时、关联 `event_key`/`task_id`。
- 密钥只走环境变量（`FEISHU_WEBHOOK_URL`、`DINGTALK_WEBHOOK_URL`/`DINGTALK_SECRET`、`SMTP_*`），与企微分支的 `WECOM_BOT_SECRET` 规则一致，**不入库、不回显**。
- 限流：每渠道每分钟上限（配置），超限进入延迟队列；企微群消息沿用 4096 字节 Markdown 截断。
- **触达对象**（小团队多用户场景）：
  - 站内通知默认**单播**给事件所有者（预警规则的 `owner_user_id`、信号的订阅者）；`system.*`、`review.daily` 这类广播事件按 `min_role` 发给所有角色不低于该值的用户。
  - 外部渠道（企微群 Webhook、飞书、钉钉、邮件）是**全局配置**，一条路由即全员可见。默认只有 `review.daily`、`system.data_source_down`、`task.failed` 走外部群；`alert.triggered`、`signal.new_*` 默认只走站内与“所有者已绑定的企微账号私聊”（沿用企微分支的身份绑定）。
  - 管理员可在路由上开启“预警共享到群”，此时预警触发才进入外部群；`min_role` 对外部群不生效。
  - `min_role` 的含义：接收该事件所需的最低角色；高优先级事件（如 `system.*` 失败类）只发给 trader 及以上，避免 viewer 被系统消息打扰。
- 既有 `push_task`（开市/收盘摘要）保留为“定时摘要”，其投递记录统一写入 `notify_delivery`（`task_id` 非空）。

### D5 信号闭环评估 `OutcomeEvaluator`
- 口径（借鉴 DSA `backtest_engine` 语义）：
  - 入场价：信号日**次一交易日开盘价**（避免未来函数）；若次日一字板无法成交，标记 `unfillable`。
  - 评估日：入场后第 N 个交易日收盘，N ∈ {1, 3, 5, 10}。
  - 基准：信号所属市场指数（A 股默认上证指数，可按板块切换为沪深300/中证1000）。
  - 字段：`return_pct`、`benchmark_return_pct`、`excess_pct`、`direction_correct`（买点要求收益 > 0，卖点要求收益 < 0）、`max_favorable_pct`、`max_adverse_pct`、`hit_stop`、`hit_target`、`first_hit`。
  - 止损/目标：`kind=pattern` 取形态预测的 `pre_ref_price`；`kind=strategy` 取策略信号的 `stop_ref_price`；**`kind=bsp` 没有现成价位**（`bsp_index` 不存特征，`bsp_grade` 只产出分数/定性/文案），由适配器按结构规则推导、不改 `bsp_index` 表结构：买点止损 = 该买点所属笔的最低点，目标 = 最近一个中枢的上沿（ZG）；卖点反之（止损 = 笔最高点，目标 = 中枢下沿 ZD）。结构缺失时允许为空，`hit_stop`/`hit_target` 相应为空而不是 false。
- 调度：每个交易日收盘数据入库后运行一次，评估所有已到期的 `active` 信号。
- 统计：按 `kind/type/kl_type/grade_score 区间` 分组的胜率、平均超额、盈亏比；供信号中心、绩效页、推送阈值使用。
- 与现有 `performance_store`/`monitor_store` 的关系：它们继续负责“策略/监控”口径；`signal_outcome` 是“信号”口径，两者并存，绩效页增加一栏“信号口径”即可。

### D6 选股器
- 内置策略（代码注册，不做 YAML/自然语言）：`bsp_fresh`（近 N 日新买卖点，最低评分）、`pattern_pending`（待确认形态且弧级预测偏强）、`strategy_active`（活跃策略信号）、`ma_trend`（均线多头）、`volume_breakout`（放量突破）。
- 流程：股票池 → 硬过滤（剔除 ST、最低成交额、价格区间、最低市值，市值取 `meta_sync` 快照）→ 策略打分 → 排序 → 取前 N。
- **股票池口径**：`bsp_fresh`/`pattern_pending`/`strategy_active` 只能覆盖“已有 K 线且已完成结构计算”的股票；目前 DuckDB 全库仅约 49 只。因此股票池提供两档：
  - `computed`（默认）：已入库并已计算的股票，无需额外数据准备。
  - `full_a`：全 A 约 5000 只，**需要先做日线回填并批量计算结构**，这是一项独立的数据准备任务（BaoStock 回填 + 全量结构计算的耗时评估）。§13 Q2 已确认**本期不做**，列为后续可选任务；回填完成后，日终计算量随之上升，需要给日终循环加“股票池分级”（只对自选/监控/近期信号股票做盘中 tick，全量只做日终）。
- 输出：`screening_run`（策略、参数、股票池、截止日）+ `screening_item`（代码、得分、命中理由、关联 `signal_event_id`）。
- 动作：结果可一键加入自选分组或监控组；运行可入 `TaskManager` 以展示进度。

### D7 数据源韧性 `DataSourceManager`
- 范围：**业务实时数据**（个股实时行情、指数行情、板块涨幅、涨停池）。K 线历史入库仍走现有 `ChanAnalyse/DataAPI`，不改。
- 提供者（A 股）：腾讯行情（主）、新浪行情（备）、AkShare（指数/板块/涨停池，主）；每个提供者实现统一接口 `get_quotes(codes)` / `get_index_quotes()` / `get_sector_ranking()` / `get_limit_pool(date)`。
- 机制：按接口配置提供者顺序；连续失败 N 次熔断 M 分钟；超时默认 5 秒；失败自动切换下一提供者；结果带 `provider` 字段。
- 健康表 `data_source_health`：最近成功/失败时间、连续失败数、平均耗时、当前熔断状态；供“数据中心”页与诊断接口读取。
- 缓存：实时快照进程内缓存（默认 30 秒），避免多个规则重复拉取。

### D8 新闻与公告证据
- 来源：东财公告（AkShare `stock_notice_report`，主）、一家搜索 API（博查或 Tavily，需 Key，可选）、RSS（可选）。
- 存储 `news_item`：来源、代码（可空，空表示大盘/行业新闻）、标题、URL、发布时间、摘要、原文哈希（去重）、原始 JSON。
- 使用点：问答（`/api/qa` 上下文追加相关公告/新闻）、监控归因、大盘复盘、信号详情侧栏。
- 采集：每日收盘后按“自选 ∪ 监控 ∪ 近期信号”代码集合拉取；大盘新闻按来源整体拉取。

### D9 组合持仓
- 表：`portfolio_account`、`portfolio_trade`、`portfolio_cash`、`portfolio_position`（由成交推导的当前持仓与成本，**移动加权平均**成本法；FIFO 列为后续可选）。
- 关联：成交可填 `signal_event_id`（可空），用于“按信号统计真实持仓收益”。
- 导入：CSV 模板（日期、代码、方向、数量、价格、费用）；不做券商 API 同步。
- 计算：持仓市值用 `DataSourceManager` 实时价（盘中）或收盘价；汇总盈亏、当日盈亏、仓位比例。

### D10 大盘复盘与情绪
- 每日收盘后生成 `market_review`：主要指数涨跌、涨跌家数、涨停/跌停数、连板高度、板块涨幅前后 N、北向/成交额（可得时）、相关新闻、LLM 摘要（可选）。
- `market_sentiment_snapshot` 存广度/涨停等量化指标的时间序列，供后续观察。
- 复盘生成后按路由推送（默认企微群 Webhook，若已配置）。

### D11 多市场
- 市场注册（代码内常量 + 代码归一化函数）：`cn`（A 股）、`hk`、`us`。`signal_event`、`news_item`、`portfolio_*` 增加 `market` 字段（默认 `cn`）。
- A 股：全功能。港股/美股（Phase 4，可选）：实时行情；日线入库与纳入复盘按 §13.1 P4-R2 移出本期（BaoStock 管线只服务 A 股）；**不做**其公告/新闻/基本面同步与 QFQ 规则适配的深度改造。
- 代码格式统一为 `{market}.{code}`（如 `sz.000001`、`hk.00700`、`us.MSFT`），与 DuckDB 既有 A 股代码一致；早期草案写作 `{market}:{code}`，未采用。

### D12 LLM 增强
- `llm_usage` 表记录每次调用：提供方、模型、输入/输出 token、耗时、费用估算（单价可配）、调用场景（qa/attribution/review/screen_rerank）。
- 提供方：保留 OpenAI 兼容为主；可选增加 Anthropic、Gemini 原生协议（requests 实现，无新依赖）；提供方配置增加 `fallback_chain`。
- 费用与用量在“系统 → LLM”页展示；超预算（月度阈值）时降级为不调用 LLM 并站内提示。

### D13 任务与诊断 `TaskManager`
- `task_run` 表：类型、状态（queued/running/succeeded/failed/cancelled）、进度（0–100）、参数、错误、起止时间。
- 实现：进程内 asyncio 队列，按类型限制并发（如 `bsp_catchup`=1、`screening`=1、`news_fetch`=1）；服务重启后遗留 `running` 标记为 `failed`。
- 接入：新模块的后台作业全部走 `TaskManager`；现有循环（`_meta_sync_scheduler`、`_bsp_tick_loop`、`_bsp_eod_loop`、`_strategy_eod_loop`）**不改调度**，仅在每次执行时登记一条 `task_run` 以便观测。
- SSE：`GET /api/tasks/stream` 推送状态变化；页面“系统 → 任务”展示。
- 诊断：`GET /api/system/doctor` 汇总 PG、DuckDB、LLM、各数据源健康、通知渠道配置完整性、最近失败任务。
- **收盘后链路（日终作业顺序）**：当日 K 线入库 → 信号适配器同步 → 日终买卖点/策略计算（现有循环）→ 再同步一次 → `OutcomeEvaluator` → `AlertEngine` 日线评估 → 大盘复盘 → 定时摘要推送。后五步由 TaskManager 按固定顺序串行执行。
- **当日 K 线入库的触发**：目前 `download_kl.py` 是独立进程、人工运行（企微设计 §20 记录测试阶段如此）。本设计把“日终自动灌数”纳入 Phase 1（§13 Q1 已确认）：TaskManager 在配置时间（默认 15:35）以子进程方式调用现有入库脚本，先检查水位（当日 K 线是否已存在）避免重复灌数，并提供“手动灌数”按钮。灌数范围**沿用脚本现状：只灌 DuckDB 中已有 K 线的股票**，测试阶段不扩到全市场。**只调用，不改编排逻辑与 DataAPI**。

### D14 工程与 CI
- 新增 `pytest` 配置与 `tests/` 目录（`WebAPI` 的 store/service 层以内存 SQLite 或临时 PG 测试，规则引擎用构造数据）。
- 本地门禁脚本 `Script/ci_gate.sh`：`python -m compileall`、`ruff check`（新增依赖，仅检查新代码与改动文件）、`pytest -q`。
- GitHub Actions 仅作为可选文件提供（网络受限时不作为交付门槛）。
- Docker 不做；打包沿用现有启动方式。

### D15 前端信息架构
- 新增页面：`/signals` 信号中心、`/alerts` 预警中心（替换现有空壳）、`/screener` 选股（替换空壳）、`/portfolio` 持仓、`/review` 大盘复盘、`/data` 数据中心。
- 扩展页面：`/system` 增加“通知路由”“任务”“LLM 用量”三个标签；绩效页增加“信号口径”视图。
- 权限码：`menu:signals`、`menu:alerts`、`menu:screener`、`menu:portfolio`、`menu:review`、`menu:data`，以及 `notify:manage`、`alert:manage`、`portfolio:manage`。
- 权限种子：现有权限种子只在 `init.sql`，而 `CLAUDE.md` 已声明该文件与实物漂移。因此新权限码由 `system_store` 的惰性 DDL 写入（`INSERT ... ON CONFLICT DO NOTHING`），并按惯例授权：viewer 获得 `menu:signals`、`menu:review`、`menu:data` 的只读访问；trader 及以上获得全部 `menu:*` 与 `alert:manage`、`portfolio:manage`；仅管理员获得 `notify:manage`。`init.sql` 不改。

---

## 7. 数据模型（新增表，全部惰性 DDL，并同步追加到 `update-win.sql`/`update-mac.sql`）

| 表 | 关键字段 | 说明 |
|---|---|---|
| `signal_event` | id, kind, market, code, kl_type, type, direction, time_key, dedup_key(唯一), grade_score, payload JSONB, source_ref, status, backfilled, first_seen_at, last_seen_at, closed_at | 统一信号；`backfilled=true` 为存量回填，不触发事件 |
| `signal_outcome` | signal_event_id, horizon, entry_date, entry_price, eval_date, return_pct, benchmark_code, benchmark_return_pct, excess_pct, direction_correct, max_favorable_pct, max_adverse_pct, hit_stop, hit_target, first_hit, status | 唯一 (signal_event_id, horizon) |
| `alert_rule` | id, name, owner_user_id, market, codes JSONB, rule_type, params JSONB, enabled, cooldown_minutes, max_triggers_per_day, notify_level | 预警规则 |
| `alert_trigger` | id, rule_id, code, triggered_at, snapshot JSONB, message, dedup_key | 触发记录 |
| `notification` | id, user_id, event_type, title, body, ref_type, ref_id, read_at | 站内通知 |
| `notify_route` | id, event_type(唯一), channels JSONB, min_role, enabled, format | 事件→渠道路由 |
| `notify_delivery` | id, event_type, event_key, task_id, channel, target, status, attempts, error, latency_ms, created_at | 投递日志 |
| `screening_run` / `screening_item` | run: strategy_key, params JSONB, market, universe, as_of, item_count, task_run_id; item: run_id, code, score, reasons JSONB, signal_event_id | 选股 |
| `news_item` / `news_source` | item: source, market, code, title, url, published_at, summary, content_hash(唯一), raw JSONB | 新闻公告 |
| `portfolio_account` / `portfolio_trade` / `portfolio_cash` / `portfolio_position` | account: name, market, base_currency; trade: account_id, code, side, qty, price, fee, traded_at, signal_event_id; position: account_id, code, qty, avg_cost, updated_at | 持仓 |
| `market_review` / `market_sentiment_snapshot` | review: trade_date(唯一), market, payload JSONB, markdown, llm_used; snapshot: trade_date, market, breadth JSONB | 复盘 |
| `task_run` | id, kind, status, progress, params JSONB, error, started_at, ended_at, request_id | 任务 |
| `llm_usage` | id, scene, provider, model, prompt_tokens, completion_tokens, latency_ms, cost, created_at | LLM 用量 |
| `data_source_health` | provider, api_name(联合唯一), last_success_at, last_failure_at, consecutive_failures, avg_latency_ms, breaker_open_until, last_error | 数据源健康 |

---

## 8. API 契约（新增/替换路由）

| 路由文件 | 端点（前缀 `/api`） | 权限 |
|---|---|---|
| `routers/signals.py` | `GET /signals`（kind/type/code/kl_type/date/status/评分筛选，分页）、`GET /signals/{id}`、`GET /signals/stats`、`POST /signals/{id}/close` | `menu:signals` |
| `routers/alerts.py`（替换空壳） | 规则 CRUD、`POST /alerts/{id}/enable|disable|test`、`GET /alerts/{id}/triggers`、`GET /alerts/notifications`、`POST /alerts/notifications/{id}/read` | `menu:alerts` / `alert:manage` |
| `routers/notify.py` | 路由 CRUD、`GET /notify/channels`、`POST /notify/channels/{channel}/test`、`GET /notify/deliveries` | `notify:manage` |
| `routers/screener.py`（替换空壳） | `GET /screener/strategies`、`POST /screener/runs`、`GET /screener/runs`、`GET /screener/runs/{id}`、`POST /screener/runs/{id}/promote`（加入自选/监控） | `menu:screener` |
| `routers/portfolio.py` | 账户/成交 CRUD、`GET /portfolio/{id}/positions`、`GET /portfolio/{id}/summary`、`POST /portfolio/{id}/import` | `menu:portfolio` / `portfolio:manage` |
| `routers/review.py` | `GET /review/latest`、`GET /review?from=&to=`、`POST /review/generate` | `menu:review` |
| `routers/news.py` | `GET /news?code=&source=&from=`、`POST /news/refresh` | 登录即可 |
| `routers/data.py` | `GET /data/sources/health`、`POST /data/sources/{provider}/reset-breaker`、`GET /data/quotes?codes=` | `menu:data` |
| `routers/tasks.py` | `GET /tasks`、`GET /tasks/stream`（SSE）、`POST /tasks/{id}/retry`、`POST /tasks/{id}/cancel` | 登录即可 |
| `routers/system.py`（扩展） | `GET /system/llm/usage`、`GET /system/doctor` | 管理员 |

---

## 9. 分阶段计划

> 工作量为单名开发者的粗估，含自测与联调；每阶段结束需跑通 `Script/ci_gate.sh` 并在 Debug 页冒烟。

### Phase 0 基线固化（约 1 周）
- 提交主干未提交的 20 多个文件（用户已确认为完成品，可原样提交）：按主题分几次提交（配置/形态检测与买卖点、前端图表与页面、清理图片）。
- 将 `feat/wecom-integration` 合回主干：完成 Task 11–13（`app.state.wecom_bot` 暴露、绑定迁移、重连、未知设置键 422），解决 `app.py`/`qa.py`/`update-*.sql` 冲突。
- 新增 `pytest` 配置、`tests/` 骨架、`Script/ci_gate.sh`、`THIRD_PARTY_NOTICES.md`；对现有 store 层补冒烟测试（不改行为）。
- 冻结契约清单写入 `CLAUDE.md`：惰性 DDL、SQL 增量脚本、权限种子、信号/通知模块边界。

### Phase 1 信号触达与闭环（约 5 周）
- `signal_event` + 适配器（买卖点、形态、策略、监控）；`SignalService` 提供查询/关闭/统计；60 秒同步循环与首次回填。
- 日终自动灌数（TaskManager 定时调用现有入库脚本 + 水位检查 + 手动按钮），以及日终作业顺序编排（见 D13）。
- `alert_rule`/`alert_trigger` + `AlertEngine`（行情类定时评估、信号类事件驱动）。
- `Notifier`：吸收企微推送器与 `push_task`；新增 `in_app`、`feishu_webhook`、`dingtalk_webhook`、`email`；`notify_route`/`notify_delivery`。
- `OutcomeEvaluator`（T+1/3/5/10，次一交易日开盘入场，基准对比）。
- 前端：信号中心、预警中心；系统页“通知路由”；绩效页“信号口径”。
- 验收：新买卖点落库后 2 分钟内出现在信号中心并按路由推送；存量历史信号只回填、不产生推送；预警规则可创建/启停/查看触发历史并有抑制；收盘后灌数与评估自动串行完成，到期信号自动回填结果；分组统计可查。

### Phase 2 选股、数据韧性与新闻（约 5 周）
- `DataSourceManager` + 腾讯/新浪/AkShare 提供者 + `data_source_health`；预警引擎与持仓估值切换到该管理器。
- 选股器：五个内置策略、硬过滤、`screening_run/item`、一键加入自选/监控；股票池默认 `computed`（见 D6）。
- 新闻公告：东财公告 + 可选搜索 API + RSS；接入问答上下文、归因、信号详情。
- 前端：选股页、数据中心页（数据源健康、重新拉取、断路器复位）。
- 验收：任一行情源失效时业务功能自动切换且数据中心可见；选股在 `computed` 股票池上 1 分钟内、在 `full_a` 股票池（若已回填）10 分钟内完成筛选并可导入监控；问答回答可引用当日公告。

### Phase 3 组合、复盘与 LLM 增强（约 4 周）
- 组合持仓账本 + CSV 导入 + 实时估值 + 按信号统计。
- 每日大盘复盘 + 情绪快照 + 复盘推送；`ReviewService` 可手动触发。
- `llm_usage`、多协议提供方（可选）、费用阈值降级；系统页“LLM 用量”。
- 前端：持仓页、复盘页。
- 验收：导入 CSV 后持仓与盈亏与手工计算一致；收盘后自动生成复盘并推送；LLM 用量可按场景/模型查询。

### Phase 4 多市场、任务运维与 CI 收尾（约 4 周，多市场部分可选）
- 港股/美股：市场注册、代码归一化、日线入库、实时行情、纳入复盘（可选，若不需要可跳过并缩短 1.5 周）。**实施裁定见 §13.1 P4-R2：日线入库与缠论结构移出本期，只交付报价基础。**
- `TaskManager` + `task_run` + SSE + 现有循环登记；`doctor` 诊断接口。
- 前端：系统页“任务”；数据中心增加诊断面板。
- 测试补齐关键路径（信号适配去重、预警抑制、评估口径、通知路由、选股过滤）；`ci_gate.sh` 纳入启动文档。
- 验收：所有后台作业在任务页可见并有进度；诊断接口能指出任一失效组件；`ci_gate.sh` 5 分钟内跑完。

总计约 19 周（多市场裁剪后约 17.5 周）。

---

## 10. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 主干未提交改动与企微分支合并冲突 | Phase 0 延期 | 先提交主干改动，再合并；按文件逐个解决，合并后跑 Debug 冒烟 |
| 实时行情源接口变更或限流 | 预警/估值失效 | 多源降级 + 30 秒缓存 + 熔断；数据中心可见 |
| DuckDB 写锁与评估任务争用 | 任务失败 | 评估任务只读 DuckDB；与入库任务串行（TaskManager 同类并发=1） |
| PG 不可用 | 新模块全部不可用 | 新表依赖 PG；无 PG 时相关页面提示并禁用，不影响看盘 |
| LLM 费用失控 | 成本 | 用量表 + 月度阈值降级；LLM 非必需路径 |
| 范围蔓延（B 全功能） | 延期 | 多市场与 LLM 多协议标为可选；每阶段独立验收，可随时停在某一阶段 |
| DSA 移植代码许可合规 | 法务 | `THIRD_PARTY_NOTICES.md` + 文件头声明 |

---

## 11. 留给实现者的决定
- 各 store 的具体 SQL 与索引命名（遵循现有 `*_store.py` 风格）。
- 前端组件拆分与样式（沿用 `Front/src/views` 现有布局）。
- 提供者的具体请求细节（URL、字段映射、重试参数）。
- pytest fixture 的搭建方式。
- 文案与表格列顺序。

---

## 12. 我替你做的判断（可纠正）

1. **多市场**：A 股优先，港股/美股仅行情 + 指数 + 复盘，放 Phase 4 且可选。
2. **组合**：手工账本 + CSV 导入，不同步券商。
3. **通知渠道顺序**：站内 → 企微（群 Webhook/机器人）→ 飞书 → 钉钉 → 邮件。
4. **新闻来源**：东财公告为主，搜索 API 与 RSS 可选。
5. **LLM**：OpenAI 兼容为主，Anthropic/Gemini 原生协议可选。
6. **基准指数**：默认上证指数，可切换。
7. **入场口径**：次一交易日开盘价。
8. **成本法**：移动加权平均；FIFO 延后。
9. **CI**：本地门禁脚本为准，GitHub Actions 可选。
10. **现有后台循环不改调度**，只登记任务状态。
11. **新信号判定**：以 `signal_event` 台账为准、60 秒同步；存量只回填不通知。
12. **买卖点止损/目标位**：按结构规则推导（笔极值 / 中枢沿），允许为空，不给 `bsp_index` 加列。
13. **触达对象**：站内单播给所有者；预警与新股信号默认不进外部群，管理员可开启共享。
14. **权限种子**：由 `system_store` 惰性 DDL 写入，viewer 只读信号/复盘/数据，trader 全功能，`notify:manage` 仅管理员。

---

## 13. 评审后确认的决定（2026-12-05 用户已答）

| # | 问题 | 决定 | 对计划的影响 |
|---|---|---|---|
| Q1 | 日终 K 线自动灌数是否纳入本期 | **纳入 Phase 1**。补充约束：灌数**只针对 DuckDB 中已有 K 线的股票**，测试阶段不对全市场灌数与分析（与现有 `download_kl.py` 的行为一致，自动化只是定时调用它）。 | TaskManager 定时调用 + 水位检查 + 手动按钮；估算含在 Phase 1。 |
| Q2 | 选股股票池是否扩到全 A | **先不扩**，Phase 2 在已计算股票池（`computed`）上交付。 | “全 A 回填 + 日终计算分级”列为独立可选任务，不在本期估算内。 |
| Q3 | 主干 20 多个未提交文件的状态 | **已完成，可原样提交**。 | Phase 0 第一步：按主题分几次提交到主干，再合并企微分支。 |

### 13.1 Phase 4 裁定（2026-12-06）

| # | 问题 | 决定 |
|---|---|---|
| P4-R1 | 港美报价是否默认开启 | **默认开启**（`HK_US_QUOTE_ENABLED=1`）；上游失败/断开时该提供者只返回 A 股结果，不重试、不影响 A 股链路（fail-safe）。 |
| P4-R2 | 港美日线灌数与缠论结构 | **明确不在 Phase 4**：现有灌数管线只服务 BaoStock A 股，港美需新采集器与结构入口；本期只交付报价基础。 |
| P4-R3 | 任务中心与诊断的权限 | 任务中心**登录即可查看**（不走菜单权限）；取消任务与 `/api/system/doctor` 需要 `manage`。 |

---

## 附录 A：DSA 借鉴与不采纳清单

**借鉴（思路或语义）**：数据源健康/熔断/降级、通知路由与投递日志、信号 T+N 评估字段、每日复盘要素、任务状态可视化、诊断接口。

**移植（代码级，带许可声明）**：飞书/钉钉/邮件的协议实现。

**不采纳**：SQLAlchemy 存储层、pipeline 框架、LLM 主导分析、多 Agent、自然语言策略、ETF 轮动、社交情绪、期权链、Electron、插件/MCP、15 渠道全量、16 数据源全量。
