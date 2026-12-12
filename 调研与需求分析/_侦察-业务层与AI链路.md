# 侦察报告：现有业务层 + AI 分析 + 信号触达链路

> 侦察日期：2026-12-12
> 侦察范围：`E:\CodingWork\01csh\chan.py\WebAPI\`（158 个 py 文件）+ `front/src/`（页面清单）
> 目的：为「接入麦蕊(mairui)新数据后的新增分析与 AI 策略」设计提供**代码事实**基线
> 约定：每条结论后带 `file:line`；标注 **【事实】** 的是代码可验证的，标注 **【推断】** 的是我的判断

---

## 0. 顶层结构速览

```
WebAPI/
├── main.py            FastAPI 入口（/api/health、/api/auth/*、/api/klines）
├── app.py             应用组装 + lifespan 内置调度协程（7 个后台 loop）
├── config.py          PG_DSN / DUCKDB_PATH / LLM env / LLM 预算
├── init.sql           PG 基线 schema（571 行）
├── update-win.sql     PG 增量 schema（807 行，含信号/预警/选股/新闻/组合/复盘/企微）
├── <业务 store>       bsp_store / pattern_store / stock_store / monitor_store /
│                      strategy_store / qa_store / llm_store / llm_usage_store /
│                      performance_store / chan_config_store / watchlist_store / system_store
├── <缠论派生>         bsp_grade / bsp_ladder / bsp_progress / bsp_sure / bsp2_* / bsp3_* /
│                      fractal_strength / pattern_detector / pattern_meta / serializer
├── incremental_engine.py   买卖点补算引擎（水位驱动）
├── chan_service.py    缠论计算服务（/api/klines 与 AI 结构注入共用）
├── data/              多源行情门面（tencent / sina / akshare）+ 健康/熔断
├── agents/            LLM Agent（registry / router / runner / context / pipeline / tools）
├── alerts/            预警引擎（事件驱动 + 盘中 + 日终）
├── notify/            通知分发（6 渠道）
├── signals/           统一信号台账 + T+N 结果评估
├── screening/         选股器（factors / strategies / runner / screener_store）
├── strategy_engines/  策略扫描引擎（vp_entry / vol_breakout / macd / bsp_reader）
├── tasks/             TaskManager + 日终链路 + 新闻采集任务
├── news/ review/ portfolio/ wecom/   新闻 / 复盘 / 组合 / 企微
└── routers/           22 个路由文件
```

**【事实】** 后端是「DuckDB（K 线只读）+ PostgreSQL（全部业务表）+ 外部免费行情 API（实时）」三层，没有第四个数据源。`WebAPI/config.py:8-13` 是唯一的路径/DSN 配置点。

---

## 1. 模块地图

### 1.1 核心与缠论派生层

| 模块 | 职责 | 读 | 写 |
|---|---|---|---|
| `main.py` | `/api/health`、`/api/auth/*`、`/api/klines`（K 线 + 全量缠论 + 形态 overlay） | DuckDB `kline`、PG `stock`（ST 判定）、PG `chan_stable_prefix`（缓存） | PG `chan_stable_prefix`（缓存） |
| `chan_service.py` | 缠论计算服务；`get_serialized_chan()` 被 `/api/klines` 与 AI 结构注入共用 | DuckDB（经 `CChan`） | 同上（写缓存） |
| `serializer.py` | 把 `CChan` 序列化成前端 JSON（含**现算**形态 `pattern[]`） | 内存 `CChan` | — |
| `cache.py` | `chan_stable_prefix` 缓存（`klines_json`/`pattern_json` 完整响应短路） | PG | PG |
| `incremental_engine.py` | 买卖点补算引擎：水位驱动 + 增量续算 + 整套替换落库 | DuckDB `kline`、PG `chan_snapshot`/`recompute_cursor` | PG `bsp_index`/`chan_structure`/`chan_snapshot`/`recompute_cursor` |
| `bsp_store.py` | `chan_structure`/`bsp_index`/`chan_snapshot` DAO + `query_bsp` | PG `bsp_index` LEFT JOIN `stock` | PG 三表 |
| `bsp_grade.py` | 内部阶梯 → 用户可读「强度分 0-100 + 定性 + 操作建议」 | 纯计算 | — |
| `bsp_ladder.py` | 三轴阶梯（进度/佐证/分型）推导，落 `bsp_index.ladder` | 内核 feature | — |
| `fractal_strength.py` | 分型强弱 L3-1/L3-2/L3-3（纯只读，输入三根合并 K 线） | 纯计算 | — |
| `bsp_progress.py` / `bsp_sure.py` | 进度轴 / 确认态推导 | 纯计算 | — |
| `bsp2_*.py` / `bsp3_*.py` | 二类/三类买卖点的确认、阶梯、时间轴 | 纯计算 | — |
| `pattern_detector.py` | 4946 行；8 买点形态 + 8 卖点形态检测 + 置信分三轴 | 内存（`bi_list` 端点 + K 线 OHLCV） | — |
| `pattern_meta.py` | `PATTERN_META`（22 形态文案/评分项）+ `DETECT_PARAMS` 单出口 | — | — |
| `pattern_store.py` | `pattern_signal` DAO | PG | PG |

**【事实】** `pattern_detector.py` 是「缠论核心的**只读消费者**」，不改 `CChan`/`CBiList`（`WebAPI/pattern_detector.py:3-5`）；全部阈值集中在 `pattern_meta.DETECT_PARAMS` 单出口（`WebAPI/pattern_detector.py:33-37`）。

**【事实】** 形态有**两条计算路径**：① `/api/klines` 走 `serializer._serialize_pattern()` 现算（`WebAPI/serializer.py:336,348-395`）；② 落库链路走 `pattern_detector` → `pattern_store.upsert_pattern_rows()`（`WebAPI/pattern_store.py:106-172`）。两者「同口径过滤」（`WebAPI/serializer.py:362-366`）。

### 1.2 业务层

| 模块 | 职责 | 读 | 写 |
|---|---|---|---|
| `stock_store.py` | `stock` / `stock_industry` / `stock_financial_report` / `stock_holder_num` / `sync_watermark` / `sync_job` | PG + DuckDB（`get_stocks_with_daily_close`） | PG |
| `meta_sync.py` | 元数据同步 6 域：identity/profile/industry/snapshot/financial/holders | **akshare**（外部） | PG |
| `markets.py` | 市场识别与代码归一（cn/hk/us），纯字符串 | — | — |
| `watchlist_store.py` | 自选分组/条目 | PG + DuckDB（收盘价） | PG |
| `monitor_store.py` | 监控（建仓→平仓）+ 归因 | PG `bsp_index` | PG `monitor`/`monitor_attribution` |
| `strategy_store.py` | 策略任务/信号/游标/B 级事件（1666 行） | PG + DuckDB | PG `strategy`/`strategy_task`/`strategy_signal`/`strategy_scan_cursor`/`strategy_signal_b_event` |
| `strategy_engines/` | 策略扫描引擎注册表 + 调度（vp_entry / vol_breakout / macd / bsp_reader） | DuckDB + PG | PG（经 `strategy_store`） |
| `performance_store.py` | 买卖点绩效聚合（样本=已平仓 monitor） | PG `monitor` | — |
| `chan_config_store.py` / `chan_config_schema.py` | 缠论参数配置单例 + schema + 重算同步任务 | PG `chan_config` | PG |
| `system_store.py` | RBAC（role/permission/app_user）+ 权限种子 | PG | PG |
| `auth.py` | JWT 鉴权 + `require_perm` | PG | — |
| `config_fingerprint.py` | 缠论配置指纹（缓存失效 + 强制全量重算判定） | 纯计算 | — |

### 1.3 数据源层

| 模块 | 职责 | 读 | 写 |
|---|---|---|---|
| `data/manager.py` | 多源门面：按接口固定顺序回退 + 30s 缓存 + 熔断 + 健康记录 | 外部 API | PG `data_source_health` |
| `data/providers/tencent.py` | 腾讯 `qt.gtimg.cn`（GBK 文本协议）个股行情 | 外部 HTTP | — |
| `data/providers/sina.py` | 新浪 `hq.sinajs.cn`（GBK 文本协议）个股行情 | 外部 HTTP | — |
| `data/providers/akshare_ext.py` | akshare：个股/指数/行业板块/涨停池/市场广度；**唯一支持 hk/us 的源** | akshare | — |
| `data/health_store.py` | `data_source_health` DAO | PG | PG |
| `signals/kl_reader.py` | DuckDB 日线只读（信号评估/复盘/预警共用），**永不抛异常** | DuckDB `kline` | — |

### 1.4 AI 层

| 模块 | 职责 | 读 | 写 |
|---|---|---|---|
| `llm_client.py` | OpenAI 兼容 `/chat/completions`；`complete`/`complete_stream`/`chat`/`chat_stream` | 外部 LLM 网关 | PG `llm_usage`（每次调用 finally 落一条） |
| `llm_store.py` | `llm_provider` 预设 CRUD + 三层配置解析 | PG + env | PG |
| `llm_prompts.py` | 4 个 prompt 常量/构造函数 | — | — |
| `llm_usage_store.py` | 用量记录 + 月度汇总 + 预算闸门 | PG `llm_usage` | PG |
| `qa_store.py` | `qa_record` / `user_setting`（**PG 不可用直接 503，无内存回退**） | PG | PG |
| `agents/registry.py` | 5 个固定 agent + 9 个 tool schema + DB 覆盖合并 | PG `agent_config` | — |
| `agents/router.py` | 一次 LLM 调用完成 intent 路由 + 实体抽取；失败关键词兜底 | LLM | — |
| `agents/runner.py` | 工具循环（最多 6 步）+ 角色注入 + 超时/异常结构化 | LLM + tools | — |
| `agents/context.py` | 组装 system + 历史窗口（默认 8 轮）+ 当前问题 | PG `wecom_setting` | — |
| `agents/pipeline.py` | 企微/Web 共用异步管线：路由→工具循环→落库；全局 LLM 并发闸 | PG `qa_session`/`qa_message` | PG |
| `agents/tools/*.py` | 4 个工具模块共 9 个可调用工具 | PG / DuckDB / 缠论计算 | PG（仅 add/remove_watchlist） |

### 1.5 信号 / 预警 / 通知 / 任务 / 触达

| 模块 | 职责 | 读 | 写 |
|---|---|---|---|
| `signals/signal_store.py` | `signal_event` / `signal_sync_state` / `signal_outcome` DAO | PG | PG |
| `signals/adapters.py` | 4 类来源 → 统一 `SignalRow`（**只读适配，不改来源表**） | PG `bsp_index`/`pattern_signal`/`strategy_signal`/`monitor`/`chan_structure` | — |
| `signals/sync.py` | 每 60s 同步一轮；首次回填不产生事件；分发新事件到通知+预警 | 上述 | PG `signal_event` |
| `signals/outcome.py` | T+1/3/5/10 结果评估（防前视口径） | DuckDB 日线（含基准 `sh.000001`） | PG `signal_outcome` |
| `alerts/alert_store.py` | `alert_rule`/`alert_trigger`/`notification` | PG | PG |
| `alerts/indicators.py` | 7 类行情规则判定（MA/MACD/RSI/量比…），纯计算 | — | — |
| `alerts/quotes.py` | 实时行情适配（委托 `data.manager`） | 外部 API | — |
| `alerts/alert_engine.py` | 三条触发路径（事件/盘中/日终）+ 抑制（冷却/上限）+ 去重 | PG + DuckDB + 外部 API | PG `alert_trigger` + 通知 |
| `notify/notifier.py` | 一事件→一路由→多渠道→投递日志；**永不抛出** | PG `notify_route` + `app_user` | PG `notify_delivery` + `notification` |
| `notify/channels/*.py` | 6 渠道：in_app / wecom_bot / wecom_webhook / feishu_webhook / dingtalk_webhook / email | 外部 HTTP / SMTP | PG `notification`（in_app） |
| `tasks/task_manager.py` | 进程内任务队列 + `task_run` 台账 + SSE 订阅 | PG `task_run` | PG |
| `tasks/eod.py` | 日终链路：15:35 灌数 → 17:00 后链四步 | DuckDB + 子进程 `Data/download_kl.py` | PG `task_run` |
| `tasks/news.py` | 每日新闻采集调度 | — | PG `news_item` |
| `news/news_service.py` | 东财公告 + 可选搜索 + RSS，合并入库 | 外部 HTTP | PG `news_item` |
| `news/context.py` | `build_news_context()` → AI prompt 片段 | PG `news_item` | — |
| `review/service.py` | 每日大盘复盘：采集→模板→可选 LLM→落库→推送 | 外部 API + PG `news_item` | PG `market_review`/`market_sentiment_snapshot` + 通知 |
| `portfolio/*` | 组合账户/现金/成交/持仓（持仓由成交流水推导） | PG + 实时行情 + DuckDB 兜底 | PG |
| `wecom/*` | 企微长连接 bot + 回调处理 + 会话 + 定时推送调度 | PG + 外部 | PG `qa_session`/`qa_message`/`push_*`/`wecom_*` |
| `screening/*` | 选股器：因子计算 + 5 策略 + 运行器 | DuckDB + PG | PG `screening_run`/`screening_item` |

---

## 2. 数据依赖矩阵

### 2.1 按功能切分

| 功能 | DuckDB `kline` | PG 业务表 | 外部实时行情 | 纯计算 |
|---|---|---|---|---|
| `/api/klines` 缠论结构 | ✅ 主源 | `stock`（ST 判定）、`chan_stable_prefix`（缓存） | ❌ | ✅ CChan |
| 形态检测（现算 + 落库） | ✅（经 CChan） | `pattern_signal` | ❌ | ✅ |
| 买卖点补算 | ✅ 主源 | `bsp_index`/`chan_structure`/`chan_snapshot`/`recompute_cursor` | ❌ | ✅ 阶梯/评级 |
| 买卖点查询 `/api/bsp` | ❌ | ✅ `bsp_index` + `stock` | ❌ | ❌ |
| 信号台账同步 | ❌ | ✅ 4 张来源表 | ❌ | ✅ 止损/目标推导 |
| T+N 结果评估 | ✅ 日线 + 指数 | `signal_event`/`signal_outcome` | ❌ | ✅ |
| 选股器 | ✅ `load_bars` | `stock`/`stock_industry`/`signal_event`/`pattern_signal`/`strategy_signal` | ❌ | ✅ 因子+策略 |
| 盘中预警 | ✅ 近 60 根日线 | `alert_rule`/`alert_trigger` | ✅ **腾讯→新浪→akshare** | ✅ 指标 |
| 日终预警 | ✅ 当日日线当行情 | 同上 + `monitor` | ❌ | ✅ |
| 组合估值 | ✅ 兜底收盘 | `portfolio_*` + `stock` | ✅ 实时优先 | ✅ 持仓推导 |
| 大盘复盘 | ❌ | `news_item` | ✅ **akshare 指数/广度/涨停池/板块** | ✅ 模板渲染 |
| 元数据同步 | ❌ | `stock` 等 6 表 | ✅ **akshare** | ❌ |
| AI 结构注入（QA/Agent） | ✅（经 CChan） | `stock`、`news_item` | ❌ | ✅ 裁剪拼装 |
| AI 全市场扫描（Agent） | ❌ | `bsp_index`/`pattern_signal` | ❌ | ❌ |
| 企微开盘/收盘推送 | ✅ 自选收盘 + 水位 | `watchlist`/`bsp_index`/`pattern_signal`/`push_*` | ✅ **akshare 指数（直连，不走 manager）** | ✅ 渲染 |

### 2.2 免费实时行情接口使用点（**重点**）

**【事实】** 全部外部行情都是免费公开接口，共 4 条链路：

| 链路 | 接口 | 用途 | 代码位置 |
|---|---|---|---|
| 腾讯 | `https://qt.gtimg.cn/q=`（GBK，`~` 分隔） | 个股实时：名称/现价/昨收/今开/量/高/低/额 | `WebAPI/data/providers/tencent.py:1-11,40-49` |
| 新浪 | `https://hq.sinajs.cn/list=`（GBK，逗号分隔） | 个股实时（同上） | `WebAPI/data/providers/sina.py:1-12` |
| akshare | `stock_zh_index_spot_em` / `stock_board_industry_name_em` / `stock_zt_pool_em` / `stock_zh_a_spot_em` / 港美股 | 指数、板块、涨停池、广度、港美 | `WebAPI/data/providers/akshare_ext.py:337-494` |
| akshare（**绕过 manager**） | `ak.stock_zh_index_spot_em(symbol="沪深重要指数")` | 企微开盘/收盘推送的指数段 | `WebAPI/wecom/pushers/common.py:21-50` |
| akshare（元数据） | `stock_info_sh/sz/bj_name_code`、`stock_profile_cninfo`、`stock_zh_a_spot_tx`、`stock_board_industry_cons_em`、三表、股东户数 | 元数据 6 域 | `WebAPI/meta_sync.py:781-1260` |
| 东财公告 | `news/providers/eastmoney.py` | 新闻 | `WebAPI/news/news_service.py:1-14` |

**【事实】** 行情回退顺序**按接口固定**，不可配置：`quotes` = `tencent → sina → akshare`；`index_quotes`/`sector_ranking`/`limit_pool` = `akshare → tencent`（腾讯仅个股）；`breadth` = `akshare` 独占（`WebAPI/data/manager.py:44-52`）。港美股只有 akshare，且受 `HK_US_QUOTE_ENABLED` 开关控制（`WebAPI/data/manager.py:94-102,314-317`）。

**【事实】** 门面有 30s 行情缓存（`DATA_QUOTE_CACHE_SECONDS`）、60s 广度缓存、连续 3 次数据源故障开熔断 300s，冷却后只放行一个探测（`WebAPI/data/manager.py:36-39,142-155`）。**所有 `get_*` 永不抛异常，失败返回空值**（`WebAPI/data/manager.py:5-7`）。

### 2.3 「缺数据只能留空」的地方（**重点**）

**【事实】** 以下位置因为没有数据源而**显式留空**，不是 bug 而是设计：

| 位置 | 留空字段 | 原因（代码注释） |
|---|---|---|
| `signal_event.payload.stop/target`（bsp 类） | 止损/目标可为 `None` | 结构缺失或推导价位落在信号价错误一侧时**宁可不给**（`WebAPI/signals/adapters.py:101-137,162-176`） |
| `signal_event.payload.stop/target`（pattern 类） | 同上 | 预测参考价只能作目标或失效线二选一，落在错误一侧两者都不给（`WebAPI/signals/adapters.py:233-254`） |
| `signal_outcome.hit_stop/hit_target/first_hit` | `None`（不是 `False`） | payload 缺 stop/target（`WebAPI/signals/outcome.py:81-107`） |
| `signal_outcome` 全部收益字段 | `None` + `status='unfillable'` | 入场日一字板无法成交（`WebAPI/signals/outcome.py:14-15,134-140`） |
| `bsp_index.grade_score/grade_qual` | `NULL` = 未评估 | 读取侧按「未评估」处理，不猜分数（`WebAPI/update-win.sql:243`） |
| `pattern_signal.score/qual` | `NULL` = 未评估 | 同上；`score_min` 过滤会排除 NULL 行（`WebAPI/pattern_store.py:192`） |
| `bsp_index.ladder` | `NULL` = 未定级 | 非一买类型 / 不可评估；旧 `ladder_of_legacy` 兜底已退役（`WebAPI/bsp_store.py:440-444`） |
| 选股 `price`/`change_pct`/`industries`/`name` | 空串或 `None` | PG 不可用时 `_load_stock_meta` 返回 `{}`（`WebAPI/screening/runner.py:273-296`） |
| `stock.total_mv` 缺失 | 硬过滤**保留**该股 | 与 SQL `NULL < x` 语义一致（`WebAPI/screening/strategies.py:588`） |
| `kline.turnover` 缺失 | 硬过滤**剔除**该股 | 流动性门槛失败关闭（`WebAPI/screening/strategies.py:589-590`） |
| 复盘 payload 各段 | 「（暂无数据）」 | 单一数据源失败不中断整条链路（`WebAPI/review/service.py:111-117,269-310`） |
| 收盘推送「较昨日新增」段 | 「暂不可用」 | 信号源失败不写当日快照，避免空基线污染次日（`WebAPI/wecom/pushers/market_close.py:125-133`） |
| `news_context` / 归因新闻 | 空串 / 空列表 | 新闻故障不影响问答与归因主流程（`WebAPI/news/context.py:73-79`） |

**【推断】** 这套「失败开放 + 显式留空」是全项目的一致工程风格，接入麦蕊新数据时应沿用：新增字段一律允许 NULL，读取侧明确区分「0」与「未取到」。

---

## 3. 缠论结论的落库与消费

### 3.1 表职责与读写

| 表 | 存什么 | 谁写 | 谁读 |
|---|---|---|---|
| `chan_structure` | 已确认缠论结构 JSONB（`bi`/`seg`/`zs`/`seg_zs`） | `incremental_engine.persist_full_set`（`WebAPI/bsp_store.py:883`） | `signals/adapters.bsp_stop_target`（推导止损/目标）、`bsp_store.get_chan_structure` |
| `bsp_index` | 买卖点索引：code/kl_type/autype/bsp_date/bsp_type/is_buy/price/time_key + `is_sure`/`ladder`/`entry_point`/`entry_method`/`entry_level`/`grade_score`/`grade_qual` | 同上（**整套替换 DELETE→INSERT**，`WebAPI/bsp_store.py:880-886`） | `/api/bsp`、`/api/bsp/aggregate`、信号适配器、选股器、企微推送、`monitor_store._fill_bsp_context`、AI `query_recent_bsp` |
| `chan_snapshot` | `CChan` pickle（BYTEA）+ `config_fingerprint` | 同上 | `incremental_engine` 增量续算（`trigger_load` 只算未确认尾部） |
| `recompute_cursor` | (code, kl_type, autype) → 已处理水位 | 同上（**同事务推进**，游标与数据同生共死） | `incremental_engine.list_stale_keys` |
| `chan_stable_prefix` | `/api/klines` 完整响应体短路缓存（`klines_json`/`pattern_json`/`kline_last_ts`） | `cache.ChanCache.set` | `/api/klines`、`get_serialized_chan` |
| `pattern_signal` | 形态信号：pattern_type/date/confirm_time_key/price/ref_line_high/low/score/qual/invalid/veto/detail JSONB/direction | `pattern_store.upsert_pattern_rows`（upsert + 清理本次未覆盖的旧行，`WebAPI/pattern_store.py:106-172`） | `/api/pattern`、信号适配器、选股器、企微推送、AI `query_recent_patterns` |
| `strategy_signal` | 策略信号：task_id/code/signal_date/state/is_buy/entry_ref_price/stop_ref_price/payload/params_version/frozen/ret_5d/10d/15d/outcome | `strategy_store.upsert_signals` | `/api/strategy/signals`、信号适配器、选股器、`/api/strategy/signals/for-monitor` |
| `strategy_signal_b_event` | 一信号多 B 级事件 × 独立绩效 | 同上 | `/api/strategy/signals/{id}/b-events` |
| `signal_event` | **统一信号台账**：kind(bsp/pattern/strategy/monitor)/market/code/kl_type/type/direction/time_key/`dedup_key` 唯一/grade_score/payload JSONB/source_ref/status/backfilled/first_seen_at/last_seen_at/closed_at | `signals/sync.sync_once` → `signal_store.upsert_kind` | `/api/signals`、选股器（`bsp_fresh`）、预警引擎、通知 |
| `signal_sync_state` | 每类来源的首次回填水位 | `signal_store`（**仅在首次非空读取+写入成功后**落行） | `sync_once` 判定是否回填 |
| `signal_outcome` | T+N 结果：signal_event_id/horizon/entry_date/entry_price/eval_date/return_pct/benchmark_code/benchmark_return_pct/excess_pct/direction_correct/max_favorable_pct/max_adverse_pct/hit_stop/hit_target/first_hit/status | `signals/outcome.evaluate_due` → `signal_store.upsert_outcomes` | `/api/signals/{id}`、`/api/signals/stats` |
| `market_review` / `market_sentiment_snapshot` | 每日复盘 payload + markdown + llm_used；广度快照 | `review/service.generate`（**同一事务**，`WebAPI/review/service.py:503-510`） | `/api/review` |

### 3.2 信号同步循环（60s）

**【事实】** `WebAPI/signals/sync.py:37-42` 定义 4 类适配器：`bsp` / `pattern` / `strategy` / `monitor`。`sync_once` 逐类执行（`WebAPI/signals/sync.py:47-104`）：

1. 适配器读来源表（**只读**，分页取全 500/页）；
2. `signal_store.upsert_kind(rows, kind)` 写台账；
3. 若 `persisted` 为假 → 记 `failed`，**不做失效标记**（读到了不等于写成功了，`WebAPI/signals/sync.py:82-88`）；
4. 若本轮是首次非空读取 → `backfilled=True`，**不产生新事件**（`WebAPI/signals/sync.py:91-95`）；
5. 已存在状态行的类，首次插入的去重键才进 `new` → `dispatch_new_events`；
6. 某键不再出现 → `invalidate_missing` 标失效。

**【事实】** `dispatch_new_events` 做两件事：发 `signal.new_{kind}` 通知 + 交给 `alert_engine.on_new_events` 匹配用户规则（`WebAPI/signals/sync.py:119-144`）。

**【事实】** 4 类适配器的 `dedup_key` 构造：
- bsp：`bsp:{code}:{kl_type}:{bsp_type}:{time_key}`（`WebAPI/signals/adapters.py:34-35`）
- pattern：`pattern:{code}:{kl_type}:{pattern_type}:{confirm_time_key}`（`WebAPI/signals/adapters.py:38-41`）
- strategy：`strategy:{task_id}:{code}:{signal_date}`（task 必须入键，否则不同任务同股同日互相吞掉，`WebAPI/signals/adapters.py:330`）
- monitor：`monitor:{id}:entry` / `monitor:{id}:settle`（`WebAPI/signals/adapters.py:376,401`）

**【事实】** bsp 类的止损/目标**从 `chan_structure` 几何推导**，不改 `bsp_index` 表结构：买点 `stop=min(笔两端)`、`target=中枢 high`；卖点镜像（`WebAPI/signals/adapters.py:101-137`）。结构缓存按 `(code, kl_type, autype)` 隔离，避免复权口径互相污染（`WebAPI/signals/adapters.py:151-157`）。

### 3.3 T+N 评估口径

**【事实】**（`WebAPI/signals/outcome.py:1-16` 文档字符串 + `110-242` 实现）：

| 项 | 口径 |
|---|---|
| 周期 | 固定 `HORIZONS = (1, 3, 5, 10)`（`WebAPI/signals/outcome.py:29`） |
| 入场日 | 日线中 `date` **严格大于**信号 `time_key` 日期部分的第一根；入场价取该根 **open**（绝不用信号当天收盘） |
| 评估日 | 入场日之后的第 N 根（入场根不算 N=1）；不足则该期不产出 |
| 收益 | `return_pct = (eval_close / entry_open - 1) * 100` |
| 基准 | 默认 `sh.000001`，同一入场日 `open` → 评估日 `close`；`excess_pct = return - benchmark` |
| 有利/不利 | 多头取窗口内最高 high / 最低 low，空头对调；窗口含两端 |
| 止损/目标 | 来自 `payload["stop"]/["target"]`；缺失时命中字段为 `None` 而非 `False`；同根双命中记 `"stop"` |
| 一字板 | `open==high==low` 且相对前收涨跌绝对值 ≥ 9.5% → 该信号全部周期 `status="unfillable"`，收益字段 `None` |
| 方向正确 | buy: `return>0`；sell: `return<0`；neutral: `None` |

**【事实】** 调度分两阶段，避免近期事件占满批次：Phase A 近期（`time_key >= today-30d`，`time_key DESC` 最多 2000 条）；Phase B 历史（`id ASC` keyset 分页，每批 2000 条），直到到期集清空或 `OUTCOME_EVAL_BUDGET_SECONDS`（默认 900s）墙钟预算耗尽（`WebAPI/signals/outcome.py:357-423`）。日线按 `(code, start)` 每轮缓存；单事件失败只记录不中断整批。

### 3.4 买卖点评级与阶梯

**【事实】** `bsp_index` 落三组派生列：
- `ladder`：三轴竖线拼接（进度 `L1`/`L2` → 佐证 `L2-1/2/3` → 分型 `L3-1/2/3`），`L4` 为已确认单值（`WebAPI/bsp_ladder.py:1-35`）；
- `grade_score`（SMALLINT 0-100）+ `grade_qual`（很强/较强/一般/偏弱/很弱）：**只落分数与定性档位，文案由读取侧现算**（`WebAPI/bsp_store.py:152-161`）；
- `entry_point`/`entry_method`（`qjt` 区间套 / `aux` 辅助确认）/`entry_level`：介入点候选（`WebAPI/bsp_store.py:139-151`）。

**【事实】** 评级明确声明「是证据充分度，不是投资建议」，并引用项目自身回测结论「未确认信号 T+10 胜率约 41.67%、均值 -0.82%，低于随机」（`WebAPI/bsp_grade.py:35-45`）。

**【事实】** `bsp_index` **不落 feature 字段**，`1p` 类型混了「无结构中枢的笔背驰」与「趋势前提不达标的降级点」两类，无法在库内拆分（`WebAPI/performance_store.py:16-24`）。

---

## 4. 选股器现状

### 4.1 因子从哪来

**【事实】** 因子**全部自己从 DuckDB 日线算**，没有任何外部因子库：

- `factors.load_bars(codes, days)`：**一次**批量查询（`code IN (?,...)` 参数化），固定 `K_DAY/QFQ`，以**库内最新日线**为锚回看 `days*2` 日历日再按代码截取最后 `days` 根（`WebAPI/screening/factors.py:48-117`）。返回 `date/open/high/low/close/volume/turnover/turnover_rate`。
- 计算函数（纯函数，不接触 store）：
  - `compute_ma(closes, n)` 简单均线（`WebAPI/screening/factors.py:120-135`）
  - `compute_volume_ratio(volumes, n=5)` 今日量/前 n 日均量（`:138-154`）
  - `breakout_flags(bars, lookback=20, vol_window=5)` → `high_20`/`vol_ratio_5`/`change_pct`（`:170-207`）
- **缺失值不伪装成 0**：`high`/`volume` 缺失一律 `None`（`WebAPI/screening/factors.py:210-221`）。

### 4.2 支持的筛选维度

**【事实】** 5 个内置策略（`WebAPI/screening/strategies.py:528-564`）：

| key | 名称 | 数据来源 | 参数 |
|---|---|---|---|
| `bsp_fresh` | 新鲜买卖点 | `signal_store.list_events(kind='bsp', status='active')` | days(1-60)/min_score/types(6 类) |
| `pattern_pending` | 待确认形态 | `pattern_store.query_patterns(predict='pending', invalid=False)` | min_score(默认 60)/direction |
| `strategy_active` | 策略在途信号 | `strategy_signal` 每个 `(task_id, code)` 最新一行 | states(4 态)/is_buy |
| `ma_trend` | 均线多头趋势 | DuckDB bars | fast/mid/slow |
| `volume_breakout` | 放量突破 | DuckDB bars | lookback(5-120)/vol_ratio |

**【事实】** 4 个**共用硬过滤**（所有策略都带，`WebAPI/screening/strategies.py:73-102`）：`min_price`/`max_price`（元）、`min_mv`（亿元）、`min_amount`（万元）。`None` 或 `<=0` 一律视为「未设置」——0 不是有意义的上下界（`WebAPI/screening/strategies.py:145-148,581-591`）。另有 ST 过滤（`stock_store.exclude_st_codes` 差集）与指数过滤（`stock.board <> INDEX_BOARD`）。

**【事实】** 股票池 = `stock_store.list_pool_codes(enabled=True, exclude_st=True, exclude_index=True)` ∩ DuckDB 有 `K_DAY/QFQ` 日线的代码，按代码顺序截断 `SCREENING_MAX_UNIVERSE`（**默认 500**）（`WebAPI/screening/runner.py:119-142`）。结果取 Top `SCREENING_TOP_N`（**默认 50**）（`WebAPI/screening/runner.py:428-431`）。

**【事实】** 评分确定性：统一 clamp 到 0-100 保留两位小数，每条带 1-3 条中文理由，每个代码至多一条结果（多信号取评分最高/时间最新/id 最大）（`WebAPI/screening/strategies.py:1-10,166-174`）。

**【事实】** 结果可一键 promote 到自选或监控（幂等计数，`WebAPI/routers/screener.py:187-215`）。

### 4.3 局限（**重点**）

**【事实】**
1. **股票池被代码顺序硬截断到 500 只**（`WebAPI/screening/runner.py:135-141`），不是按市值/流动性排序，全市场接入后覆盖面严重不足。
2. **只有 5 个策略、4 个硬过滤维度**，全部基于「价格 + 成交量 + 缠论信号」，**没有任何基本面、资金面、板块、情绪维度**。
3. **信号类策略受 `MAX_SIGNAL_PAGES=20 × 500 = 1 万条` 上限**（`WebAPI/screening/runner.py:36-37`）。
4. **策略是纯函数、不接触 store**（`WebAPI/screening/strategies.py:1-10`），这是好抽象；但 `StrategyContext` 只有 `codes`/`bars`/`signals` 三个字段（`WebAPI/screening/strategies.py:24-30`），**新增维度必须扩这个 dataclass**。
5. `min_mv` 依赖 PG `stock.total_mv` 快照列，该列由 akshare 快照域每日同步（`WebAPI/meta_sync.py:54-62`），**非实时**。
6. 运行是**同步阻塞**的（`run_run`），由 TaskManager 丢进线程（`WebAPI/screening/runner.py:373-456`）。

**【推断】** 选股器的 `StrategySpec`/`StrategyContext` 抽象质量较高，新增「资金/板块/情绪」策略的边际成本主要在：① 扩 `StrategyContext`；② 写新的 `_load_*` 预取函数；③ 扩 `_HARD_FILTER_SCHEMA`。不需要动 runner 骨架。

---

## 5. AI / LLM 分析现状（**核心章节**）

### 5.1 模型与网关

**【事实】** 走 **OpenAI 兼容 `/chat/completions`**，仅依赖 `requests`，不引入 openai/httpx SDK（`WebAPI/llm_client.py:1-20,51-52`）。

**【事实】** 配置三层解析，**每请求实时取、不缓存进程内**（`WebAPI/llm_store.py:227-255`）：
1. PG `llm_provider` 中 `active=true` 的预设（至多一条，`activate_provider` 事务内先全置 false 再置目标 true）；
2. 环境变量 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` / `LLM_TIMEOUT`（默认 60s）；
3. 均无 → `None`（路由侧转 503「LLM 未配置」）。

**【事实】** 模型名**不硬编码**，完全由 PG 预设或 env 决定。四个调用入口：

| 函数 | 用途 | 流式 | tools | scene |
|---|---|---|---|---|
| `complete(system, prompt, timeout, config, scene)` | 非流式补全 | ❌ | ❌ | 复盘 `review`、归因 `attribution` |
| `complete_stream(...)` | 流式补全 | ✅ | ❌ | Web QA `qa` |
| `chat(messages, tools, tool_choice, ...)` | 多轮非流式 | ❌ | ✅ | Agent 路由 `agent` |
| `chat_stream(...)` | 多轮流式事件 | ✅ | ✅ | Agent 工具循环 `agent` |

**【事实】** 每次调用（含失败）在 `finally` 落一条 `llm_usage`：scene/provider/model/prompt_tokens/completion_tokens/latency_ms/cost；**请求前若 `budget_exceeded()` 为真直接抛 `LLMError("LLM 月度预算已用尽")`，不发请求**（`WebAPI/llm_client.py:190-200,274-277`）。`scene="test"` 不设闸门（管理员预算用尽仍需验证供应商）。流式无 usage 时按 `max(1, len//4)` 估算补齐（`WebAPI/llm_client.py:128-154`）。预算来自 `LLM_MONTHLY_BUDGET` / `LLM_PRICE_INPUT_PER_1K` / `LLM_PRICE_OUTPUT_PER_1K`，非法值一律回退 0（=不限/不计价）（`WebAPI/config.py:36-63`）。

### 5.2 Prompt 模板清单

**【事实】** `WebAPI/llm_prompts.py` 共 4 套：

| 名称 | 位置 | 用途 | 覆盖 |
|---|---|---|---|
| `DEFAULT_SYSTEM_PROMPT` | `:15-77` | 缠论量化拓扑专家 + 资深全栈架构师双重身份；Step1 几何定义 / Step2 走势分类 / Step3 完全分类推演；输出协议 5 段 | 可被 `user_setting(key='system_prompt')` 覆盖 |
| `ATTRIBUTION_SYSTEM_PROMPT` | `:85-101` | 监控归因：二选一「缠论失效」或「计算逻辑错误」 | — |
| `REVIEW_SYSTEM_PROMPT` + `build_review_prompt(payload)` | `:126-158` | 每日复盘解读；**只解释数据、不给买卖建议、不虚构、200 字内** | `REVIEW_LLM_ENABLED` 开关 |
| `build_attribution_prompt(monitor, news)` | `:161-187` | 归因 prompt 组装（8 个字段 + 可选新闻段） | — |

**【事实】** Agent 层另有 5 个 agent prompt（`WebAPI/agents/registry.py:40-136`）+ 1 个路由 prompt（`WebAPI/agents/router.py:215-239`），全部以 `DEFAULT_SYSTEM_PROMPT` 为蓝本裁剪，共同遵守 `_DISCIPLINE`（不输出买卖建议、不承诺收益/胜率、不给仓位指令、不虚构未取到的数据、300 字内，`WebAPI/agents/registry.py:33-37`）。**Agent prompt 可被 PG `agent_config.system_prompt` 覆盖**（非空生效；`enabled=false` 的 agent 从注册表剔除，`WebAPI/agents/registry.py:338-349`）。

### 5.3 送进 LLM 的上下文结构（**最关键**）

#### 5.3.1 Web QA（`POST /api/qa`）

**【事实】** 组装顺序（`WebAPI/routers/qa.py:69-82,132-168`）：

```
system = user_setting.system_prompt 或 DEFAULT_SYSTEM_PROMPT
prompt = [缠论结构上下文] + [近期公告与新闻] + 【用户问题】{question}
```

**结构上下文**（`build_structure_context`，`WebAPI/agents/tools/chan_structure.py:46-113`）——裁剪上限硬编码（`:19-23`）：

| 段 | 内容 | 上限 |
|---|---|---|
| 一、最近K线 | `O/H/L/C/V` 摘要（**无成交额、无换手、无涨跌幅**） | 最近 **20** 根 |
| 二、笔 | `dir` + 起止时间价格 + `（未确认）`标注 | 最近 **10** 笔 |
| 三、线段 | 同上 | 最近 **3** 段 |
| 四、笔中枢 | `[起→止] ZG/ZD/中枢` | 最近 **3** 个 |
| 五、线段中枢 | 同上 | 最近 **3** 个 |
| 六、买卖点 | `买/卖 types @时间 价格` | 最近 **5** 个 |

**【事实】** 结构上下文**只有 code/period 都传了才注入**（`WebAPI/routers/qa.py:135-136`）；任何失败静默返回空串（`WebAPI/agents/tools/chan_structure.py:52-54,112-113`）。头部明确标注「自动注入的最近片段，仅作分析参考；『未确认』为动态未完成结构」（`:107-110`）。

**【事实】** 新闻上下文（`build_news_context`，`WebAPI/news/context.py:67-81`）：按 code 读最近 **5** 条，渲染为 `- YYYY-MM-DD 标题（来源）`（**只有标题，无正文/摘要/链接**）。

#### 5.3.2 Agent 工具循环（企微 + `POST /api/agent/ask`）

**【事实】** messages 组装（`WebAPI/agents/context.py:54-76`）：
```
system = spec.default_prompt + "今天是 {today}，当前用户角色 {role}。回答用简洁中文，手机端阅读，默认不超过 300 字。"
history = 最近 max_history_turns 轮（默认 8，来自 PG wecom_setting）
user = 当前问题
```
**结构上下文不预注入**——Agent 必须自己调工具取（`WebAPI/agents/registry.py:40-58` 明确写了工作步骤）。

**【事实】** 9 个可调用工具（`WebAPI/agents/registry.py:187-328` + `runner.TOOL_FUNCS:48-58`）：

| 工具 | agent | 返回内容 | 数据源 |
|---|---|---|---|
| `search_stock(query)` | structure/monitor | 最多 5 个候选 `code name` | PG `stock` |
| `get_chan_structure(code, period)` | structure | **同上 6 段结构上下文**（与 Web QA 同一函数） | DuckDB + CChan |
| `query_recent_bsp(days, min_grade, bsp_type, is_buy)` | market | 前 20 条：`code 名称 日期 买/卖类型 分数 确认态` | PG `bsp_index` + `stock` |
| `query_recent_patterns(days, direction)` | market | 前 20 条：`code 名称 日期 类型 方向 分数 有效/失效 [预测]` | PG `pattern_signal` |
| `list_watchlist()` | monitor | 全部分组 + 股票（**只有 code+name，无价格**） | PG |
| `list_monitoring(keyword)` | monitor | 监控中股票：代码/名称/级别/起始价/盈亏 | PG `monitor` |
| `add_watchlist(code)` / `remove_watchlist(code)` | monitor | 写操作，**需 trader 角色** | PG |
| `get_help()` | helper | 静态帮助文案 | — |

**【事实】** 工具结果写回 messages 时**截断到 8000 字符**（`WebAPI/agents/runner.py:39,89-93`）。工具循环最多 **6 步**（`MAX_STEPS`，`WebAPI/agents/runner.py:32`）。`user_role` **只由 runner 按函数签名注入，LLM 伪造的同名参数一律丢弃**（`WebAPI/agents/runner.py:186-207`）。连续两次同类工具异常 → 放弃该工具并追加固定文案（`WebAPI/agents/runner.py:388-397`）。

#### 5.3.3 复盘与归因

**【事实】** 复盘 payload（`WebAPI/review/service.py:485-493`）→ 紧凑 JSON 整体塞进 prompt（`WebAPI/llm_prompts.py:148`）：
```
{trade_date, market, indices[{name,price,change_pct}], breadth{up,down,flat,up_ratio,limit_up,limit_down,median_change_pct,total_amount},
 limit_pool[{code,name,price,change_pct,seal_amount,streak,industry}] 前10,
 sectors{top[5],bottom[5]}{code,name,change_pct,leader},
 news[{title,source,published_at,url}] 前10}
```

**【事实】** 归因 prompt（`WebAPI/llm_prompts.py:161-187`）只有 8 个字段：代码/名称/K线级别/建仓价/平仓价/最终盈利%/监控开始时间/平仓时间 + 可选新闻标题。**没有任何结构数据、没有 K 线、没有买卖点上下文**。

### 5.4 「LLM 现在能看到什么 / 看不到什么」（**明确清单**）

#### ✅ 能看到

| 类别 | 具体内容 | 注入点 |
|---|---|---|
| 缠论结构 | 最近 20 根 K 线 OHLCV、最近 10 笔、3 段、3+3 中枢、5 买卖点（含未确认标注） | `WebAPI/agents/tools/chan_structure.py:19-23` |
| 买卖点信号 | 全市场近 N 日买卖点：代码/名称/日期/类型/评级分/确认态（**最多 20 条**） | `WebAPI/agents/tools/market_scan.py:26-69` |
| 形态信号 | 全市场近 N 日形态：代码/名称/日期/类型/方向/分数/有效态/预测三态（**最多 20 条**） | `WebAPI/agents/tools/market_scan.py:72-115` |
| 新闻标题 | 单股最近 5 条公告标题+来源；复盘时全市场前 10 条 | `WebAPI/news/context.py:67-81`；`WebAPI/review/service.py:481-483` |
| 大盘（仅复盘） | 五大指数、涨跌广度、涨停池前 10（含封单资金/连板数）、板块前后各 5 | `WebAPI/review/service.py:469-483` |
| 自选/监控 | 分组列表、监控中股票的建仓价与盈亏 | `WebAPI/agents/tools/monitor.py` |
| 交易结果（仅归因） | 建仓价/平仓价/盈亏%/时间 | `WebAPI/llm_prompts.py:161-187` |

#### ❌ 看不到（**接入麦蕊后最直接的增量空间**）

| 缺失项 | 说明 |
|---|---|
| **成交额 / 换手率** | 结构上下文 K 线只有 `O/H/L/C/V`，**没有 amount/turnover/turnover_rate**（`WebAPI/agents/tools/chan_structure.py:59`）。而 DuckDB `kline` 表**有** `turnover`/`turnover_rate` 列（`WebAPI/screening/factors.py:69-70`）——**数据在库里但没进 prompt** |
| **涨跌幅 / 均线 / MACD / RSI** | 结构上下文完全不含技术指标；`alerts/indicators.py` 有 MA/MACD/RSI 实现但只给预警用 |
| **资金流向** | `stock.main_net_inflow` 列存在（`WebAPI/stock_store.py:234`）但**没有任何 LLM 路径读它**；全库 grep 无「北向/融资融券/龙虎榜」 |
| **板块/行业归属** | 单股结构上下文不含行业；`stock_industry` 表存在但 AI 工具不读 |
| **市值/估值** | `stock.total_mv/float_mv/pe_ttm/pb` 存在但 AI 工具不读 |
| **股东户数 / 财务三表** | `stock_holder_num` / `stock_financial_report` 存在但 AI 工具不读 |
| **多级别联立** | Agent 一次只能调一个 `period`，**没有「日线+30分+5分」同时给 LLM 的机制**（虽然 `resolve_sub_level` 在计算层存在，`WebAPI/chan_service.py:122-135`） |
| **买卖点评级细节** | `query_recent_bsp` 只给 `grade_score` 数字，**不给 `grade_qual`、不给 `ladder` 三轴、不给 `entry_point`** |
| **形态评分明细** | `query_recent_patterns` 只给总分，**不给 `PATTERN_META` 的三轴评分项/注意事项** |
| **信号 T+N 历史表现** | `signal_outcome` 表（胜率/超额/命中止损目标）**完全没有 AI 工具读取**——LLM 无法知道「这类信号历史上表现如何」 |
| **市场情绪（单股视角）** | `market_sentiment_snapshot` 只在复盘用；单股问答看不到当日大盘情绪 |
| **实时行情** | Agent 工具链**完全没有实时行情工具**；`data.manager.get_quotes` 只给预警/组合/复盘用 |
| **龙虎榜 / 涨停原因 / 概念题材** | 全库无相关代码 |

**【推断】** 结论：现有 LLM 是「**纯缠论结构 + 信号列表 + 新闻标题**」的窄视角，**没有任何量价指标、资金面、板块、情绪、估值、历史胜率**。这正是麦蕊新数据最直接的落点——大部分是「加一个 tool / 加一段 context」而非重构。

### 5.5 agents/ 各文件职责

| 文件 | 职责 | 关键行 |
|---|---|---|
| `registry.py` | 5 个固定 agent 骨架（structure/market/monitor/helper/fallback）+ 9 个 tool 的 OpenAI function schema + `TOOL_MIN_ROLE` + `effective_agents()`（骨架叠加 PG `agent_config` 覆盖） | `:139-182,187-328,332-349` |
| `router.py` | 一次 LLM 调用完成 intent 路由 + code/period 抽取；`router_mode` 支持 `tools`（强制 tool_choice）/ `json` 两种；置信度 < `router_confidence_min`（默认 0.6）→ `clarify` 反问；**LLM 失败/输出不可解析 → 关键词正则兜底**（`WebAPI/agents/router.py:357-383,444-466`） | `:215-281,444-466` |
| `runner.py` | 单 agent 多步函数调用执行器；同步执行，文本增量经 `on_delta` 回调；白名单 + 角色校验；工具放单 worker 执行器 + `future.result(timeout=剩余)` 兜底（孤儿线程不等待）；整体 deadline | `:32-58,159-213,260-436` |
| `context.py` | 组装业务 agent 最终 messages：system（agent prompt + 日期/角色/风格约束）+ 历史窗口 + 当前问题 | `:54-76` |
| `pipeline.py` | 企微/Web 共用异步管线：读历史→路由→（clarify/disabled 直接落库）→`asyncio.Semaphore` 全局 LLM 并发闸（`WECOM_LLM_CONCURRENCY` 默认 4）→线程增量桥接到 asyncio.Queue→落库；**无论路由/LLM/工具失败都落库并返回，不抛** | `:37-53,229-435` |
| `tools/chan_structure.py` | `search_stock` + `get_chan_structure` + `build_structure_context`（Web QA 与 Agent 共用） | `:46-143` |
| `tools/market_scan.py` | `query_recent_bsp` + `query_recent_patterns` | `:26-115` |
| `tools/monitor.py` | `list_watchlist` / `list_monitoring` / `add_watchlist` / `remove_watchlist`（写需 trader） | 全文 |
| `tools/helper.py` | `get_help` 静态文案 | `:6-32` |

### 5.6 qa_store 会话怎么存

**【事实】** 存在**两套并行**的会话存储：

| 表 | 用途 | 归属 | 位置 |
|---|---|---|---|
| `qa_record` | 旧版 Web QA：question/answer/starred/created_at，按 `user_id` 隔离 | `chan_user(id)` | `WebAPI/init.sql:545-554`；DAO `WebAPI/qa_store.py:46-60` |
| `user_setting` | 系统提示词等用户设置 | `chan_user(id)` | `WebAPI/init.sql:556-561` |
| `qa_session` | 新版（企微 + Web Agent）：channel/status/last_code/last_period/last_active_at | `app_user(id)` | `WebAPI/update-win.sql:286-296`；DAO `WebAPI/wecom/session_store.py:59-77` |
| `qa_message` | 消息行：role/content/agent/intent/confidence/entities JSONB/tool_calls JSONB/tokens_in/out/latency_ms/status/error/wecom_msg_id/req_id | `qa_session(id)` | `WebAPI/update-win.sql:298-322`；DAO `WebAPI/wecom/session_store.py:79-95` |

**【事实】** `qa_message` 有 `wecom_msg_id` 部分唯一索引用于企微回调重发去重（`WebAPI/update-win.sql:320`）。`tool_calls` 只存 `[{name, ok, ms}]`，**不含参数值里的敏感内容**（`WebAPI/update-win.sql:310`）。

**【事实】** 两套的降级策略**相反**：`qa_store` PG 不可用直接 503 无内存回退（`WebAPI/qa_store.py:21-33`）；`session_store` 走 `wecom/session_store.py`。

**【推断】** `qa_record`（旧）与 `qa_session`/`qa_message`（新）并存，`/api/qa` 仍写旧表、`/api/agent/ask` 写新表。新增 AI 功能应走新表。

---

## 6. 预警与通知

### 6.1 alert_rule 支持的触发类型

**【事实】** 11 种（`WebAPI/alerts/indicators.py:21-33`），路由层按 `_REQUIRED_PARAMS` 校验必填键（`WebAPI/routers/alerts.py:31-43,70-98`）：

| rule_type | 类别 | params 必填 | 判定 |
|---|---|---|---|
| `price_above` / `price_below` | 行情 | `threshold` | 现价 ≥/≤ 阈值 |
| `pct_change` | 行情 | `threshold` | 涨跌幅 ≥ 阈值（负阈值 = 跌超） |
| `volume_ratio` | 行情 | `threshold` | 当日量 / 前 5 日均量 ≥ 阈值 |
| `ma_cross` | 行情 | `fast`, `slow` | 昨 fast≤slow 且今 fast>slow |
| `macd_cross` | 行情 | — | 昨 DIF≤DEA 且今 DIF>DEA（需 ≥35 根） |
| `rsi_threshold` | 行情 | `threshold` | Wilder RSI ≥/≤ 阈值（`above` 切换） |
| `bsp_new` / `pattern_new` / `strategy_new` | 信号 | — | 事件驱动，匹配 `signal_event.kind` |
| `monitor_pnl` | 日终 | `threshold` | `(close/entry-1)*100 ≤ -abs(threshold)` |

**【事实】** 行情类规则必须给 `code` 或 `codes`（否则 422，`WebAPI/routers/alerts.py:90-98`）。`QUOTE_RULES = RULE_TYPES[:7]`（前 7 项，`WebAPI/alerts/indicators.py:36`）。

**【事实】** 判定统一把 `quote["price"]` 当「今日收盘」追加到 `history`（**不含当日**）末尾再算；历史不足返回 `None`（不触发也不报错，`WebAPI/alerts/indicators.py:138-243`）。现价缺失或 ≤0（停牌/未开盘）不判定（`:146-148`）。

### 6.2 alert_engine 三条触发路径

**【事实】**（`WebAPI/alerts/alert_engine.py:1-16`）

| 路径 | 入口 | 时机 | 行情来源 |
|---|---|---|---|
| ① 事件驱动 | `on_new_events(events)` | `signals/sync.dispatch_new_events` 调用 | 无（用事件 payload） |
| ② 盘中定时 | `run_quote_rules(now)` | `app._alert_quote_loop`，每 `ALERT_QUOTE_SECONDS`（默认 300s），**只在交易时段**（周一至周五 09:30-11:30 / 13:00-15:00，`:62-80`） | `fetch_quotes`（腾讯→新浪→akshare） |
| ③ 日终 | `run_eod(now)` | `tasks/eod.POST_STEPS` 的 `alert_eod` | **DuckDB 最新日线充当当日行情**（`price=close`、`pre_close=前收`，`:456-478`） |

**【事实】** 抑制规则 `_should_fire`（`:149-170`）：
- **冷却**：`cooldown_minutes`（默认 240）内不重复触发；
- **当日上限**：`max_triggers_per_day`（默认 3），用 `alert_store.count_triggers_since(rule_id, 当日0点)`；
- 0 表示不限。

**【事实】** 触发动作固定「先写 `alert_trigger`，**写入成功才发通知**」——`dedup_key` 冲突时 `record_trigger` 返回 `None`，因此不会重复通知（`:209-248`）。`dedup_key` 构造：
- 事件类：`{rule_id}:{event_id}`（`:335`）
- 行情类：`{rule_id}:{code}:{minute_key}`（分钟级，`:400`）
- 监控浮亏：`{rule_id}:monitor:{monitor_id}:{day}`（`:542`）

**【事实】** `test_rule(rule_id)` 试算**不写触发记录、不发通知**；信号类与 `monitor_pnl` 无法单次试算（`:584-648`）。

### 6.3 notify 渠道

**【事实】** 6 个渠道实现（`WebAPI/notify/channels/`）：`in_app`、`wecom_bot`、`wecom_webhook`、`feishu_webhook`、`dingtalk_webhook`、`email`。

**【事实】** 分发契约（`WebAPI/notify/notifier.py:1-15,169-214`）：
- 一个事件 → 一条路由（`notify_route`）→ 若干渠道 → 逐条写 `notify_delivery`；
- **永不抛出**；单渠道失败不影响其余渠道；
- 接收者：`owner_user_id` 非空只投该用户，否则按路由 `min_role` 广播（`system_store.list_user_ids_with_min_role`）；
- `in_app` 与 `wecom_bot` **逐个接收者投递**（`PER_RECIPIENT`），群 Webhook/飞书/钉钉/邮件**每事件只投一次**（渠道读环境变量）；
- `unbound`/`not configured` 记 `skipped`，真正发送错误记 `failed`。

**【事实】** 7 个事件类型的默认路由种子（`WebAPI/update-win.sql:500-513`）：

| event_type | channels | min_role |
|---|---|---|
| `signal.new_bsp` / `signal.new_pattern` / `signal.new_strategy` | `["in_app"]` | viewer |
| `alert.triggered` | `["in_app", "wecom_bot"]` | viewer |
| `task.failed` | `["in_app"]` | trader |
| `review.daily` | `["in_app", "wecom_webhook"]` | viewer |
| `system.data_source_down` | `["in_app", "wecom_webhook"]` | viewer |

### 6.4 push_scheduler 调度

**【事实】**（`WebAPI/wecom/push_scheduler.py`）

| 机制 | 实现 |
|---|---|
| 任务表 | `push_task`（key=`market_open` 09:26 / `market_close` 17:00，`trading_day_only=TRUE`，target=`group_webhook`），种子见 `WebAPI/update-win.sql:395-399` |
| 交易日感知 | `is_trading_day` 走 `ChanAnalyse.DataAPI.IngestUtil.get_calendar()`；**日历不可用时失败开放**（工作日照常视为交易日），warning 每进程只记一次（`:72-87`） |
| 时点补发 | 重启跨过推送时点后，当日未成功且距时点 ≤ **60 分钟**（开盘速览 ≤ **15 分钟**）则补发；否则记 `skipped: missed`（`:36-38,416-422`） |
| 等日终 | `market_close` 的 `params.wait_for_eod` 默认开；到点若日终未完成返回 `waiting`，每 **5 分钟**重试，最晚等到**时点 + 2 小时**超时照常发送（`:39-41,424-429`） |
| 日终判定 | 主判据 `incremental_engine.get_last_eod_ok_at()` 内存标记；缺失时用**自选抽样前 10 只**的最新日线日期最大值兜底（任一今日有 K 线即视为已入库）；水位不可读视为未知、失败开放（`:131-212`） |
| 只成功一次 | `push_log` 有 `uq_push_log_task_ok (task_id, task_date) WHERE status='ok'` 唯一索引；发送前二次复核 `already_ok_today`（`:330-336`，`WebAPI/update-win.sql:383-384`） |
| 并发保护 | 进程内 `_INFLIGHT` 集合 + 非阻塞锁，同一任务不会同时发两次（`:279-305`） |
| 循环 | 每任务一个 `_task_loop`：启动即判定一次（覆盖重启补发）；`waiting` 每 5 分钟重查；`error` 且仍在补发窗口内每 5 分钟重试；其余睡到下一时点（`:464-495`） |
| 日志双写 | `push_log` + 统一 `notify_delivery`（`event_type='push.'+key`）（`:217-248`） |

**【事实】** 开盘卡片分段（`WebAPI/wecom/pushers/market_open.py:124-154`）：指数涨跌（akshare 直连）→ 自选异动 Top5 → 今日关注（近 3 日**未确认**且 `grade_score ≥ min_grade` 默认 70 的买卖点）→ 形态预测。收盘卡片（`market_close.py:175-217`）：指数 → 自选异动 → 日终注记 → 「较昨日新增」（`push_signal_snapshot` 差分）。

**【事实】** 「自选异动」的 `change_pct` 来自 **DuckDB 最新收盘**（不是实时行情），`watchlist_store.get_folder_stocks` → `stock_store.get_stocks_with_daily_close` → `_get_latest_close_from_duckdb`（`WebAPI/watchlist_store.py:241-254`；`WebAPI/stock_store.py:1478-1545`）。

**【事实】** 推送文案统一附免责声明「证据充分度，不构成投资建议」（`WebAPI/wecom/pushers/common.py:18`）。

---

## 7. 任务运维

### 7.1 TaskManager

**【事实】**（`WebAPI/tasks/task_manager.py`）

| 能力 | 实现 |
|---|---|
| `record(kind, fn)` | **同步**执行一次任务并落 `task_run`；异常不吞，标记 failed 后原样抛出（`:219-231`） |
| `submit(kind, fn, params)` | **异步**入队后立即返回 run id；同 kind 按 `PER_KIND_CONCURRENCY` 限流；任务函数在 `asyncio.to_thread` 中执行（`:233-250`） |
| 并发限流 | `PER_KIND_CONCURRENCY = {kl_ingest:1, signal_sync:1, outcome_eval:1, alert_eod:1}`，未列出的 kind 默认 1（`:23-28,107-121`） |
| SSE 订阅 | `subscribe()` 返回有界队列（上限 200，满时丢最旧）；任务状态变化时向所有队列推送 run 字典（`:44-105`） |
| `start()` | 清理上次进程遗留的 running 行，启动队列消费协程（`:307-323`） |
| `cancel(run_id)` | 取消排队/运行中的任务（`:252-267`） |

### 7.2 日终链路顺序

**【事实】**（`WebAPI/tasks/eod.py`）

```
KL_INGEST_AT（默认 15:35）
  └─ kl_ingest：自动生成临时配置 → 子进程 Data/download_kl.py --config
     · 默认自动灌数：从 DuckDB 现有 K_DAY/QFQ 全部代码生成临时配置，finally 删除
     · KL_INGEST_CONFIG 非空时以该文件覆盖
     · 已有排队/运行的 kl_ingest 时跳过本次定时灌数（避免并发写 DuckDB）
     · 超时 KL_INGEST_TIMEOUT_SECONDS（默认 1800s）

EOD_POST_AT（默认 17:00）
  ├─ 水位检查：当日无日线 → 建一条 eod_post run 置 skipped，不跑后续
  └─ POST_STEPS 顺序执行（单步失败只记日志 + 发 task.failed 通知，不中断后续）：
     1. signal_sync   = sync.sync_once() + dispatch_new_events()
     2. outcome_eval  = outcome.evaluate_due(today)
     3. alert_eod     = alert_engine.run_eod()
     4. market_review = review_service.generate(today)
```

**【事实】** `POST_STEPS` 定义在 `WebAPI/tasks/eod.py:73-79`；`run_post_chain` 在 `:335-349`；`eod_loop` 在 `:381-392`；`EOD_CHAIN_ENABLED=0` 可整体关闭（`:49-54`）。

**【事实】** 灌数是**独立子进程**（BaoStock 会话/限频在脚本内），同步步骤用 `task_manager.record` 落 `task_run` 台账；整段在 `asyncio.to_thread` 中执行（`WebAPI/tasks/eod.py:14-16`）。子进程环境补 `PYTHONPATH` 到仓库根 + 固定 `PYTHONIOENCODING=utf-8`（`:194-209`）。

### 7.3 task_run 台账与失败处理

**【事实】** `task_run` 表（`WebAPI/update-win.sql:456-467`）：`id/kind/status/progress/params JSONB/error/started_at/ended_at`，索引 `(kind, started_at DESC)`。DAO 在 `WebAPI/tasks/task_store.py:25`。

**【事实】** 失败处理三层：
1. **单步隔离**：日终链路每步独立 try/except，失败只 `log.exception` + `_notify_failure(kind, e)`（`WebAPI/tasks/eod.py:342-349`）；
2. **任务台账**：`task_manager.record` 异常不吞，标记 failed 后原样抛出（`WebAPI/tasks/task_manager.py:5-7`）；
3. **启动对齐**：`task_manager.start()` 把遗留 running 标 failed；`screener_store.reconcile_stale_runs` 把选股 queued/running 行按其 task_run 终态收敛（`WebAPI/app.py:253-269`）。

### 7.4 全部后台调度协程清单

**【事实】**（`WebAPI/app.py:234-350` lifespan）

| 协程 | 周期 | 开关 env | 位置 |
|---|---|---|---|
| `_meta_sync_scheduler` | 3600s | `META_SYNC_INTERVAL_SECONDS` | `:76-103` |
| `_bsp_tick_loop` | 3600s（启动即跑一批） | `BSP_CATCHUP_ENABLED` / `BSP_CATCHUP_TICK_SECONDS` / `BSP_CATCHUP_BATCH`（默认 20） | `:106-130` |
| `_bsp_eod_loop` | 每日 `BSP_EOD_AT`（默认 16:30） | 同上 | `:133-157` |
| `_strategy_eod_loop` | 每日 `BSP_EOD_AT`（在 bsp 之后） | `STRATEGY_SCAN_ENABLED` | `:183-203` |
| `signal_sync.sync_loop` | 60s | `SIGNAL_SYNC_ENABLED` / `SIGNAL_SYNC_SECONDS` | `WebAPI/signals/sync.py:147-161` |
| `_alert_quote_loop` | 300s（仅交易时段） | `ALERT_QUOTE_ENABLED` / `ALERT_QUOTE_SECONDS` | `:206-231` |
| `eod_chain.eod_loop` | 15:35 + 17:00 | `EOD_CHAIN_ENABLED` | `WebAPI/tasks/eod.py:381-392` |
| `news_task.news_loop` | 每日 | `NEWS_ENABLED` | `WebAPI/app.py:289-296` |
| `WeComBot` 长连接 | 常驻 | `WECOM_ENABLED` | `:299-313` |
| `push_scheduler` | 按时点 | `WECOM_ENABLED` | `:316-324` |

**【事实】** 所有 loop 都遵循同一模式：`asyncio.to_thread` 执行阻塞 IO，单轮异常只记日志不退出循环，`CancelledError` 自然退出。

---

## 8. 前端页面清单

**【事实】** `front/src/views/` 共 16 个目录：

| 目录 | 页面文件 | 用途 | 消费 API（`front/src/api/modules/`） | MSW mock 覆盖 |
|---|---|---|---|---|
| `login/` | `LoginView.vue` | 登录 | `auth.ts` | ✅ `handlers/auth.ts` |
| `kline/` | `KLineView.vue` | K 线 + 缠论结构 + 形态 overlay + AI 问答 | `kline.ts`、`qa.ts`、`stock.ts`、`pattern.ts`、`chanConfig.ts` | ✅ `kline.ts`/`qa.ts`/`stock.ts` |
| `watchlist/` | `WatchlistView.vue` | 自选分组管理 | `watchlist.ts`、`stock.ts` | ✅ `watchlist.ts`/`stock.ts` |
| `bsp/` | `BspView.vue`、`NestingDrawer.vue` | 历史买卖点 + 区间套抽屉 | `bsp.ts`、`stock.ts` | ✅ `bsp.ts` |
| `monitor/` | `MonitorView.vue`、`SampleDrawer.vue` | 股票监控 + 归因 | `monitor.ts`、`bsp.ts` | ✅ `monitor.ts` |
| `performance/` | `PerformanceView.vue`、`SignalStatsPanel.vue` | 买卖点绩效 | `performance.ts` | ✅ `performance.ts` |
| `screener/` | `ScreenerView.vue`、`RunDialog.vue`、`PromoteDialog.vue` | 条件选股 | `screener.ts` | ❌ 无 mock |
| `signals/` | `SignalsView.vue`、`SignalDetailDrawer.vue` | 信号中心 + T+N 结果 | `signals.ts` | ❌ 无 mock |
| `strategy/` | `StrategySignalView.vue` + 6 个 Dialog + `detail_blocks/`（7 个块组件） | 策略任务与信号 | `strategy.ts` | ✅ `strategy.ts` |
| `alerts/` | `AlertsView.vue`、`RuleDialog.vue` | 预警规则与通知 | `alerts.ts` | ✅ `alerts.ts` |
| `portfolio/` | `PortfolioView.vue`、`TradeDialog.vue`、`ImportDialog.vue` | 组合账户/成交/持仓 | `portfolio.ts` | ❌ 无 mock |
| `review/` | `ReviewView.vue` | 每日大盘复盘 | `review.ts` | ❌ 无 mock |
| `data/` | `DataCenterView.vue` | 数据源健康/实时行情/灌数 | `data.ts` | ❌ 无 mock |
| `tasks/` | `TasksView.vue` | 任务台账 + SSE | `tasks.ts` | ❌ 无 mock |
| `system/` | `SystemView.vue` + 7 个 Panel（LLM 供应商/用量/通知路由/角色/用户/Doctor/企微） | 系统管理 | `system.ts`、`notify.ts`、`wecom.ts` | ✅ `system.ts` |
| `error/` | `ForbiddenView.vue` | 403 | — | — |

**【事实】** **MSW mock 当前未启用**：`front/.env` 与 `front/.env.local` 均为 `VITE_USE_MOCK=false`；`front/src/main.ts:18-21` 仅在 `import.meta.env.VITE_USE_MOCK === 'true'` 时才动态 import `./mock/browser` 并 `worker.start()`。mock handlers 覆盖 11 个模块（`front/src/mock/handlers/`），**不覆盖** screener/signals/portfolio/review/data/tasks/news/notify/wecom。

**【事实】** API base：`front/.env` 为 `http://localhost:8001/api`（本地开发直连），`front/.env.local` 为 `/api`（走 Vite 代理）。CORS 白名单含 5173/5174 + 私有网段正则（`WebAPI/app.py:364-386`）。

---

## 9. 可扩展性观察

### 9.1 已有良好抽象（**可直接复用**）

| 抽象 | 位置 | 为什么好 |
|---|---|---|
| **多源行情门面 + 熔断 + 缓存** | `WebAPI/data/manager.py` | `_API_ORDER` 按接口固定顺序；`_attempts()` 统一处理 ProviderError/unsupported/健康/熔断/探测位；`Provider.markets` 声明支持市场。新增数据源只需实现 Provider 协议 + 加一行 `_API_ORDER` |
| **Provider 协议** | `WebAPI/data/base.py` | `get_quotes`/`get_index_quotes`/`get_sector_ranking`/`get_limit_pool`/`get_breadth`；能力不支持抛 `ProviderError("unsupported")` 静默跳过 |
| **信号适配器** | `WebAPI/signals/adapters.py` | 4 类来源 → 统一 `SignalRow` TypedDict，**只读不改来源表**；新增信号类型只需加一个 `xxx_rows()` + `_ADAPTER_SPECS` 一行 |
| **选股策略注册表** | `WebAPI/screening/strategies.py:528-564` | `StrategySpec`（key/name/description/params_schema/evaluate）+ 纯函数 `evaluate(ctx, params)`；策略不接触 store |
| **Agent 工具注册表** | `WebAPI/agents/registry.py` | `TOOL_SPECS`（OpenAI function schema）+ `TOOL_FUNCS`（Python 可调用）+ `TOOL_MIN_ROLE`（角色）+ `AgentSpec.tools`（白名单）四张表分离；新增工具 = 加 schema + 加 func + 加进 agent 的 tools 列表 |
| **Agent 可覆盖** | `WebAPI/agents/registry.py:338-349` | prompt 与 enabled 都可从 PG `agent_config` 覆盖，不用改代码调优 |
| **通知路由** | `WebAPI/notify/route_store.py` + `notifier.py` | event_type → channels + min_role 存 PG，改路由不改代码；渠道实现统一 `Channel.send(target, title, body, fmt)` |
| **预警规则类型** | `WebAPI/alerts/indicators.py` | `RULE_TYPES` 元组 + `evaluate_quote_rule` 分派 + 路由层 `_REQUIRED_PARAMS` 表；新增类型 = 加元组项 + 加分支 + 加必填键 |
| **LLM 配置三层解析** | `WebAPI/llm_store.py:227-255` | 每请求实时取，切换即时生效；模型/网关完全不硬编码 |
| **LLM 用量归因** | `WebAPI/llm_client.py` | `scene` 参数贯穿 4 个入口；预算闸门 + 成本计算 + 失败也落账 |
| **缠论参数单例 + 指纹** | `WebAPI/chan_config_store.py` + `config_fingerprint.py` | 档位 + overrides → 指纹 → 缓存失效 + 强制全量重算；口径变更有据可查 |
| **失败开放 / 显式留空** | 全项目 | 门面永不抛异常；缺失一律 `None` 而非 `0`；读取侧区分「未评估」 |
| **惰性建表 + 幂等 DDL** | 各 `*_store._ensure_tables()` + `update-*.sql` | `CREATE TABLE IF NOT EXISTS` + `ALTER TABLE ADD COLUMN IF NOT EXISTS`；存量库平滑升级 |

### 9.2 硬编码 / 加一类新数据要改很多处（**需改造**）

| 问题 | 位置 | 加新数据要改几处 |
|---|---|---|
| **AI 结构上下文裁剪与拼装是硬编码的 6 段** | `WebAPI/agents/tools/chan_structure.py:19-23,46-113` | 加「资金/板块/情绪」段要改 `CTX_*` 常量 + 改 `build_structure_context` 拼装 + 改 `get_chan_structure`；**且 Web QA 与 Agent 共用这一个函数，改一处影响两条链路** |
| **Agent 工具数量与 agent 白名单硬编码** | `WebAPI/agents/registry.py:139-182,187-328`；`WebAPI/agents/runner.py:48-58` | 新增工具要同时改 4 处：`TOOL_SPECS`、`TOOL_FUNCS`、`AgentSpec.tools`、`TOOL_MIN_ROLE`（可选）；**无 DB 可配置的工具注册表** |
| **Agent 路由的目标 agent 列表硬编码在 prompt 里** | `WebAPI/agents/router.py:215-239,248-281` | 新增 agent 要改 `_ROUTE_SYSTEM` 文案 + `_ROUTE_TOOL` 的 enum（`list(AGENTS.keys())` 自动）+ `AGENTS` 字典 + 兜底正则 `_keyword_fallback`（`:357-383`） |
| **信号 `kind` 枚举散落多处** | `WebAPI/signals/sync.py:37-42`（`_ADAPTER_SPECS`）、`WebAPI/alerts/alert_engine.py:33-38`（`_SIGNAL_KINDS`/`_KIND_LABELS`）、`WebAPI/signals/sync.py:44`（`_DIRECTION_LABEL`）、`WebAPI/update-win.sql:500-513`（notify_route 种子） | 新增一类信号要改 4+ 处，且**没有集中的 kind 注册表** |
| **预警规则类型散落 3 处** | `WebAPI/alerts/indicators.py:21-38`、`WebAPI/routers/alerts.py:31-43`、`WebAPI/alerts/alert_engine.py:33-41` | 新增规则类型要改 `RULE_TYPES` + `_REQUIRED_PARAMS` + `evaluate_quote_rule` 分支 + （若为信号类）`_SIGNAL_KINDS` |
| **选股 `StrategyContext` 只有 3 个字段** | `WebAPI/screening/strategies.py:24-30` | 加维度必须扩 dataclass；且 `runner._load_signals` 按 `strategy_key` 硬编码分派（`:257-267`），新增预取要改 runner |
| **选股股票池按代码顺序截断 500** | `WebAPI/screening/runner.py:135-141` | 全市场接入后必须改排序策略（按市值/流动性/成交额），否则覆盖面失真 |
| **形态类型文案与参数在 `pattern_meta` 单文件 1072 行** | `WebAPI/pattern_meta.py:310-768` | 22 个形态的 name/brief/注意事项/评分项文案全在一个 dict；新增形态要改 `PATTERN_META` + `DETECT_PARAMS` + `pattern_detector` 检测器 |
| **`bsp_type` 枚举映射散落** | `WebAPI/bsp_store.py:27-55`（后端）、`front/src/utils/bsp.ts`（前端 TYPE_MAP）、`WebAPI/screening/strategies.py:50-70`（`_BSP_TYPE_LABELS`） | 三处各有一份标签表，注释明说「同构」——新增类型要同步三处 |
| **企微推送渲染器 key 硬编码** | `WebAPI/wecom/pushers/__init__.py`（`RENDERERS`）、`WebAPI/wecom/push_scheduler.py:411`（`key == "market_close"` 特判）、`:418`（`key == "market_open"` 特判） | 新增推送卡片要改 `RENDERERS` + 补发窗口特判 + `push_task` 种子 |
| **复盘 payload 结构硬编码** | `WebAPI/review/service.py:469-493` | 新增「情绪/资金」段要改采集 + `render_markdown` + `build_review_prompt` 消费的 JSON 结构 |
| **DuckDB 读取在多处各自实现** | `WebAPI/signals/kl_reader.py`（规范版）、`WebAPI/screening/factors.py:48-117`（批量版）、`WebAPI/wecom/pushers/market_close.py:55-82`（单股水位）、`WebAPI/wecom/push_scheduler.py:142-167`（全库水位）、`WebAPI/stock_store.py:1518+`（最新收盘）、`WebAPI/chan_service.py:174-195`（行数+最新） | **6 处独立 DuckDB 查询实现**，SQL 口径（`kl_type='K_DAY' AND autype='QFQ'`）靠复制保持一致；新增数据表（如资金流表）要在这 6 处各加一遍 |
| **`kline` 表 schema 未在 WebAPI 侧声明** | 由 `ChanAnalyse/DataAPI/KLineStore.py` 定义 | WebAPI 只按列名 SELECT；加列要同时改内核 + 6 处查询 |
| **LLM 上下文无「字段级白名单」机制** | `WebAPI/agents/tools/chan_structure.py:58-103` | 每个字段都是硬编码 f-string；没有「按 token 预算自动裁剪」或「按用户角色/场景选字段」的机制 |

**【推断】** 最值得优先改造的三处：① `build_structure_context`（AI 上下文拼装）；② Agent 工具注册表（4 处硬编码 → 单一注册表）；③ 6 处 DuckDB 读取（抽成统一 reader）。前两处直接决定「麦蕊数据能不能进 LLM」，第三处决定「新数据表要不要写 6 遍」。

---

## 10. 接入新数据（资金/板块/情绪/因子/龙虎榜等）时的复用与改造清单

### 10.1 可直接复用（**零改动或极小改动**）

| 能力 | 复用方式 | 依据 |
|---|---|---|
| **多源数据源接入** | 写一个 `MairuiProvider` 实现 `WebAPI/data/base.py` 的 Provider 协议，在 `WebAPI/data/manager.py:44-52` 的 `_API_ORDER` 加一行 | 门面已统一处理回退/缓存/熔断/健康/港美分组（`WebAPI/data/manager.py:1-22`） |
| **数据源健康展示** | 复用 `data_source_health` 表 + `/api/data/sources/health` + 前端 `DataCenterView.vue` | `WebAPI/update-win.sql:638-648`；`WebAPI/routers/data.py:67-95` |
| **定时采集调度** | 复用 `app.py` lifespan 的 loop 模式 + `task_manager.record/submit` + `task_run` 台账 | `WebAPI/app.py:76-103`；`WebAPI/tasks/task_manager.py:219-250` |
| **惰性建表 + 幂等迁移** | 照 `*_store._ensure_tables()` + `update-win.sql` 的 `ADD COLUMN IF NOT EXISTS` 模式 | `WebAPI/bsp_store.py:100-215`；`WebAPI/update-win.sql:1-20` |
| **信号台账** | 写 `mairui_rows()` 适配器（只读），在 `_ADAPTER_SPECS` 加一行，`dedup_key` 自定义 | `WebAPI/signals/adapters.py:1-10`；`WebAPI/signals/sync.py:37-42` |
| **T+N 结果评估** | 完全复用——只要 `payload` 带 `stop`/`target`，`signal_outcome` 自动算胜率/超额/命中 | `WebAPI/signals/outcome.py:110-242` |
| **通知触达** | 新增 `event_type` 写 `notify_route` 一行即可，6 渠道全部现成 | `WebAPI/update-win.sql:500-513`；`WebAPI/notify/notifier.py:169-214` |
| **预警规则** | 新增 `rule_type`（若为行情类走 `evaluate_quote_rule`，若为事件类走 `_SIGNAL_KINDS`） | `WebAPI/alerts/indicators.py:21-38`；`WebAPI/alerts/alert_engine.py:33-41` |
| **选股策略** | 新增 `StrategySpec`（纯函数）注册进 `STRATEGIES` | `WebAPI/screening/strategies.py:528-564` |
| **LLM 调用 + 用量 + 预算** | 直接用 `llm_client.complete/chat/chat_stream`，传 `scene="xxx"` 自动归因 | `WebAPI/llm_client.py:246-500` |
| **企微推送卡片** | 新增渲染器注册进 `RENDERERS` + `push_task` 加一行 | `WebAPI/wecom/pushers/__init__.py`；`WebAPI/wecom/push_scheduler.py:288-373` |
| **复盘模板** | 扩 `payload` + `render_markdown`（LLM 侧 `build_review_prompt` 整体塞 JSON，无需改） | `WebAPI/review/service.py:337-362,485-493` |

### 10.2 需要改造（**按优先级**）

| 优先级 | 改造点 | 现状 | 建议 |
|---|---|---|---|
| **P0** | **AI 上下文拼装** | `build_structure_context` 硬编码 6 段，`CTX_*` 常量写死（`WebAPI/agents/tools/chan_structure.py:19-23,46-113`）；K 线段**没有 amount/turnover/turnover_rate**（`:59`）而库里**有**（`WebAPI/screening/factors.py:69-70`） | ① 先把已有列补进 K 线段（零成本收益）；② 把「段」抽成可注册列表，每段带 `name`/`budget`/`render()`；③ 加 token 预算裁剪 |
| **P0** | **Agent 工具注册表** | 4 处硬编码（`TOOL_SPECS`/`TOOL_FUNCS`/`AgentSpec.tools`/`TOOL_MIN_ROLE`） | 抽成单一 `ToolSpec(name, schema, func, min_role, agents)` 注册表，runner 从中派生三张表 |
| **P1** | **新数据表读取** | 6 处独立 DuckDB 查询实现（见 §9.2） | 抽 `data/kl_reader.py` 扩展为统一 reader（`daily_bars` / `money_flow` / `sector`…），6 处改为调用它 |
| **P1** | **信号 kind 注册表** | 散落 4 处（`_ADAPTER_SPECS`/`_SIGNAL_KINDS`/`_KIND_LABELS`/`_DIRECTION_LABEL`/notify 种子） | 建 `signals/kinds.py` 单一注册表：`kind → adapter / label / alert_suffix / notify_event_type` |
| **P1** | **选股 `StrategyContext`** | 只有 `codes`/`bars`/`signals`（`WebAPI/screening/strategies.py:24-30`）；runner 按 `strategy_key` 硬编码预取（`WebAPI/screening/runner.py:257-267`） | 扩 dataclass 加 `money_flow`/`sectors`/`sentiment`；预取改为 `StrategySpec.requires: list[str]` 声明式 |
| **P1** | **选股股票池** | 按代码顺序截断 500（`WebAPI/screening/runner.py:135-141`） | 改为按市值/成交额排序后截断，或分批全市场 |
| **P2** | **LLM 看历史胜率** | `signal_outcome` 完全无 AI 工具读取 | 新增 `query_signal_outcome(kind, type, horizon)` 工具，让 LLM 能说「这类信号历史 T+5 胜率 X%」 |
| **P2** | **多级别联立进 LLM** | Agent 一次只能调一个 period | 新增 `get_multi_level_structure(code, periods[])` 工具，复用 `chan_service.resolve_sub_level` |
| **P2** | **买卖点/形态细节进 LLM** | `query_recent_bsp` 只给 `grade_score`；`query_recent_patterns` 只给总分 | 补 `grade_qual`/`ladder` 三轴/`entry_point`；补 `PATTERN_META` 评分项 |
| **P2** | **实时行情进 LLM** | Agent 工具链无实时行情工具 | 新增 `get_realtime_quote(codes)` 工具（复用 `data.manager.get_quotes`） |
| **P3** | **形态类型表** | `PATTERN_META` 单文件 1072 行（`WebAPI/pattern_meta.py:310-768`） | 按形态拆文件或改 DB 配置 |
| **P3** | **`bsp_type` 标签表** | 后端/前端/选股三处各一份（`WebAPI/bsp_store.py:27-55`；`front/src/utils/bsp.ts`；`WebAPI/screening/strategies.py:50-70`） | 后端单一来源 + 前端拉取 `/api/bsp/types` |

### 10.3 接入新数据时**必须注意的既有约束**

**【事实】**
1. **DuckDB 是单写锁**：灌数子进程持锁，计算侧只读；不要在灌数进程内计算（`WebAPI/incremental_engine.py:24-26`）。
2. **PG 是唯一业务存储**：所有 store 的 `_get_pg_conn()` 失败时**降级为无数据库模式**（`bsp_store`/`pattern_store`/`signal_store` 等）或**直接 503**（`qa_store`/`llm_store`）——新增 store 要明确选哪种。
3. **缠论参数变更必须走指纹**：`chan_snapshot.config_fingerprint` 不一致时必须强制全量重算，否则新旧口径买卖点会混在同一份 `bsp_index`（`WebAPI/bsp_store.py:207-212`）。
4. **`bsp_index` 整套替换**：每 `(code, kl_type, autype)` 事务内 DELETE→INSERT，`recompute_cursor` 同事务推进（`WebAPI/bsp_store.py:856-886`）。
5. **信号回填水位**：`signal_sync_state` 只在「首次非空读取 + 写入成功」后落行；**适配器读取失败不得写状态行**，否则历史信号会被当成新信号推送（`WebAPI/signals/sync.py:4-13`；`WebAPI/update-win.sql:545-550`）。
6. **T+N 评估防前视**：入场日必须严格大于信号日，入场价取 open（`WebAPI/signals/outcome.py:4-7`）。
7. **LLM 工具结果截断 8000 字符**（`WebAPI/agents/runner.py:39`）；**工具循环最多 6 步**（`:32`）；**`user_role` 只能由 runner 注入**（`:186-207`）。
8. **通知 `notify()` 永不抛出**（`WebAPI/notify/notifier.py:169-214`）；**行情门面 `get_*` 永不抛异常**（`WebAPI/data/manager.py:5-7`）。
9. **失败开放原则**：交易日历不可用按工作日全开（`WebAPI/wecom/push_scheduler.py:72-87`）；DuckDB 不可读按空处理不抛（`WebAPI/signals/kl_reader.py:1-6`）。
10. **缓存失效键**：改检测代码但不改 K 线时，`chan_stable_prefix` 的失效键（DuckDB 最新 K 线水位）不变、缓存不会自动失效，**必须手工 `UPDATE chan_stable_prefix SET pattern_json=NULL, klines_json=NULL`**（`WebAPI/update-win.sql:421-423`）。

---

## 附录 A：PG 表清单（33 张）

**init.sql（18 张）**：`chan_stable_prefix`、`chan_user`、`chan_user_permission`、`stock`、`stock_industry`、`stock_financial_report`、`stock_holder_num`、`sync_watermark`、`sync_job`、`chan_structure`、`bsp_index`、`chan_snapshot`、`watchlist_folder`、`watchlist_item`、`monitor`、`monitor_attribution`、`screener`（旧）、`alert`（旧）、`alert_notification`（旧）、`recompute_cursor`、`role`、`permission`、`role_permission`、`app_user`、`qa_record`、`user_setting`、`llm_provider`

**update-win.sql 新增（17 张）**：`strategy_signal_b_event`、`chan_config`、`chan_config_sync_job`、`pattern_signal`、`qa_session`、`qa_message`、`wecom_identity`、`wecom_setting`、`agent_config`、`push_task`、`push_log`、`push_signal_snapshot`、`task_run`、`notify_route`、`notify_delivery`、`signal_event`、`signal_sync_state`、`signal_outcome`、`alert_rule`、`alert_trigger`、`notification`、`data_source_health`、`screening_run`、`screening_item`、`news_item`、`portfolio_account`、`portfolio_cash`、`portfolio_trade`、`portfolio_position`、`portfolio_import`、`market_review`、`market_sentiment_snapshot`、`llm_usage`

**【事实】** 存在**新旧两套预警表**：`alert`/`alert_notification`（`WebAPI/init.sql:344-375`，`chk_alert_type CHECK (type IN ('price','bsp','monitor_sell'))`）与 `alert_rule`/`alert_trigger`/`notification`（`WebAPI/update-win.sql:579-634`）。当前代码只用后者。

**【事实】** 存在**新旧两套选股表**：`screener`（`WebAPI/init.sql:334-343`，只存 `conditions` JSONB）与 `screening_run`/`screening_item`（`WebAPI/update-win.sql:653-686`）。当前代码只用后者。

**【事实】** 存在**新旧两套会话表**：`qa_record` 与 `qa_session`/`qa_message`（见 §5.6）。

---

## 附录 B：路由清单（22 个 router，共 ~120 个端点）

| 前缀 | 端点 | 用途 | 数据来源 |
|---|---|---|---|
| `/api/health` | GET | 健康检查 | — |
| `/api/auth` | POST `/login`、`/me`、`/logout` | 认证 | PG `app_user`/`role`/`permission` |
| `/api/klines` | GET | K 线 + 缠论 + 形态 overlay | DuckDB + PG 缓存 |
| `/api/stocks` | GET `/industries`、`/status`、`/export-config`、``、`/{code}/meta`、`/{code}/profile`、`/{code}`；POST `/import`、``、`/sync`；DELETE `/{code}` | 股票元数据 | PG + akshare（sync） |
| `/api/watchlist` | GET/POST/PUT/PATCH/DELETE `/folders*`、`/folders/{id}/stocks*`；POST `/move` | 自选 | PG + DuckDB 收盘 |
| `/api/data` | GET `/sources/health`、`/quotes`；POST `/sources/{p}/{a}/reset-breaker`、`/ingest` | 数据源与灌数 | PG `data_source_health` + 外部 API + DuckDB |
| `/api/bsp` | GET ``、`/aggregate`、`/price-at`、`/{code}`；POST `/catch-up` | 买卖点 | PG `bsp_index` + `stock` |
| `/api/monitor` | GET ``、`/completed`、`/sources`、`/profit-series`、`/{id}`、`/{id}/profit-series`、`/{id}/attribution`、`/groups`；POST ``、`/groups`、`/{id}/end`、`/{id}/analyze`；PUT/PATCH/DELETE `/groups*` | 监控 + 归因 | PG `monitor` + `bsp_index` + LLM + `news_item` |
| `/api/news` | GET ``；POST `/refresh` | 新闻 | PG `news_item` + 东财 |
| `/api/strategy` | GET `/definitions`、`/tasks`、`/tasks/{id}`、`/tasks/{id}/detail`、`/signals`、`/signals/{id}/b-events`、`/signals/for-monitor`；POST/PATCH/DELETE `/tasks*`、`/tasks/{id}/{start,pause,resume,promote,copy}` | 策略任务与信号 | PG `strategy*` + DuckDB |
| `/api/performance` | GET `/stats`、`/samples` | 买卖点绩效 | PG `monitor` |
| `/api/portfolio` | GET/POST/PUT/DELETE `/accounts*`、`/trades`、`/positions`、`/signals`、`/cash`；POST `/accounts/{id}/import` | 组合 | PG `portfolio_*` + 实时行情 + DuckDB |
| `/api/review` | GET `/latest`、``；POST `/generate` | 大盘复盘 | 外部 API + PG `market_review` |
| `/api/screener` | GET `/strategies`、`/runs`、`/runs/{id}`；POST `/runs`、`/runs/{id}/promote` | 选股 | DuckDB + PG |
| `/api/signals` | GET ``、`/stats`、`/{id}`；POST `/{id}/close` | 信号中心 | PG `signal_event`/`signal_outcome` |
| `/api/alerts` | GET `/rules`、`/rules/{id}/triggers`、`/notifications`；POST/PUT/DELETE `/rules*`、`/rules/{id}/{enable,disable,test}`、`/notifications/read-all`、`/notifications/{id}/read` | 预警 | PG `alert_rule`/`alert_trigger`/`notification` + 外部行情 |
| `/api/notify` | GET `/routes`、`/channels`、`/deliveries`；PUT `/routes/{event_type}`；POST `/channels/{channel}/test` | 通知配置 | PG `notify_route`/`notify_delivery` |
| `/api/tasks` | GET ``、`/stream`（SSE）；POST `/{run_id}/cancel` | 任务台账 | PG `task_run` |
| `/api/system` | GET `/doctor`、`/llm`、`/llm/usage`、`/llm/usage/summary`、`/llm/budget`、`/users`、`/roles`、`/roles/{id}/users`、`/permissions`；POST/PUT/DELETE `/llm*`、`/users*`、`/roles*` | 系统管理 | PG |
| `/api/qa` | POST ``（SSE）；GET ``、`/system-prompt`；PUT `/system-prompt`；POST `/star`；DELETE `/unstarred`；PATCH `/{id}/star` | 旧版 Web 问答 | PG `qa_record` + LLM + 缠论计算 + `news_item` |
| `/api/chan-config` | GET ``、`/schema`、`/sync/status`；PUT ``；POST `/recompute`、`/sync` | 缠论参数 | PG `chan_config` |
| `/api/pattern` | GET ``、`/meta`、`/types` | 形态信号 | PG `pattern_signal` + `pattern_meta` |
| `/api/agent` | POST `/ask`（SSE） | 新版 Agent 问答 | `agents/pipeline` |
| `/api/wecom` | GET `/status`、`/agents`、`/push-tasks`、`/push-tasks/{id}/logs`、`/sessions`、`/sessions/{id}/messages`、`/identities`、`/settings`、`/logs`；POST `/reconnect`、`/push-tasks`、`/push-tasks/{id}/run`、`/identities`、`/identities/{id}/blocked`；PUT `/agents/{key}`、`/push-tasks/{id}`、`/settings`；DELETE `/push-tasks/{id}`、`/identities/{id}` | 企微管理 | PG `wecom_*`/`agent_config`/`push_*`/`qa_session` |

---

## 附录 C：关键结论一句话汇总

1. **数据三层**：DuckDB（K 线只读）+ PG（33 张业务表）+ 4 条免费行情链路（腾讯/新浪/akshare/东财），无第四源。
2. **缠论结论落 4 张表**：`chan_structure`（结构 JSONB）、`bsp_index`（买卖点索引，含 ladder/grade/entry 三组派生列）、`chan_snapshot`（CChan pickle + 配置指纹）、`pattern_signal`（形态信号）；由 `incremental_engine` 水位驱动整套替换写入。
3. **统一信号台账**：`signal_event` 由 4 个只读适配器每 60s 同步，`dedup_key` 去重，首次回填不产生事件；`signal_outcome` 做 T+1/3/5/10 防前视评估。
4. **LLM 视角极窄**：只看「最近 20 根 K 线 OHLCV + 10 笔 + 3 段 + 3+3 中枢 + 5 买卖点」+「信号列表前 20 条」+「新闻标题前 5 条」；**看不到成交额/换手/均线/MACD/资金/板块/估值/历史胜率/实时行情**。
5. **扩展性**：数据源接入、信号适配、选股策略、通知路由、预警类型、LLM 调用都有良好抽象；**AI 上下文拼装、Agent 工具注册表、6 处 DuckDB 读取是三大硬编码瓶颈**。
