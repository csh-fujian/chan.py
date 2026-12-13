# Phase 3 整阶段 review 修复 —— scoped 复审（r2）

> 审查范围：只审修复提交 **`0d5c739`** 覆盖的 M1 / M2 / m1–m9 及其回归，**不重审整阶段**。
> 文件正文以当前工作树为准（HEAD=`b902798`，已含 Phase 4/7 并行提交；`0d5c739` 是 HEAD 的祖先，已核验）。
> 审查方式：复审阶段只读（未改代码、未 `git add/commit/stash/checkout`）；**随后按用户要求对下表 4 项新发现做了修复**，修复内容与复验见文末「修复记录（r2 之后）」。修复**未提交**（工作树改动，未 `git add`）。
> 验证脚本放在仓库外（`C:/Windows/TEMP/r2verify/`），不落仓库。

# 结论

**可合并**——11 项修复全部生效且有可复现证据，回归全绿（门禁 1374 passed / 243 skipped、真 PG 子集 233 passed / 0 skipped、工具冒烟 ALL PASS），未发现修复引入的阻塞性问题；仅有 2 个低严重度新发现（都不影响 verdict）与 3 个信息项。

# 逐项核实

| 编号 | 通过/不通过 | 证据 |
|---|---|---|
| **M1** | **通过** | ① 代码：`WebAPI/predictions/sentiment.py:253-263` 昨日分位改用 `indicator_values["max_streak"]`（与今日分位**同一窗口、同一分母**），判定仍是 `p_streak > streak_pct_prev`（`:356`）。<br>② 合成「连板高度持平」：25 行、今日与昨日 `max_streak` 均为 5 且 5 不是窗口最大值 → `p_streak=0.6`、`streak_pct_prev=0.6`（相等）→ **verdict=不明确，不再判升温**；同数据用旧公式（昨日分位用 `window[:-1]`）算得 `14/24=0.5833 < 0.6`，确实会误判升温。<br>③ **真实 120 日独立复现**（`market_daily` 2026-06-18～2026-12-11，120 行）：升温 **20** 次，逐日断言 `cur_streak > prev_streak` **零违规**；窗口内持平日共 20 天。分布：样本不足 19 / 退潮 42 / 升温 20 / 高潮 6 / 不明确 32 / 冰点 1（与台账记录一致；不明确 28→32 正是被摘掉的 4 个持平误判）。<br>④ 对照：用**旧分位公式**在同一数据上复算，仍有 4 个持平日被判升温——`2026-08-14`(5→5)、`2026-11-26`(5→5)、`2026-12-03`(6→6)、`2026-12-08`(4→4)，**与上一轮 review 报告列出的 4 天完全一致**（该复算的升温总数 27 是「旧分位公式 + 新其余逻辑」的混合口径，不等于修复前的 24）。 |
| **M2** | **通过** | ① 常量 `sentiment.py:50-57`：`SENTIMENT_MIN_INDICATOR_SAMPLES = max(5, SENTIMENT_MIN_SAMPLES // 4)`，实测默认 = 5；**env 覆盖生效**（子进程实测 `SENTIMENT_MIN_INDICATOR_SAMPLES=1` → 常量 1、`=9` → 常量 9）。<br>② 合成：`seal_ratio_mean` 只有 1 个有效值（今日）+ `max_streak` 分位 1.0 → `indicator_samples=1`、`percentiles.seal_ratio_mean=None`、**verdict=不明确（不触发高潮）**、`hits=[]`。<br>③ 真实数据：`turnover_total` 有效值 1 → 分位由 `1.0` 变 `None`（不再落无意义分位）。<br>④ 影响面：真实 120 日里**没有任何一天**是「仅因新门槛而丢掉分位」（0 天）；`turnover_total` 不参与任何规则，且 `percentiles` / `turnover_total` 在 WebAPI/脚本内**无其它消费方**（已 grep）→ 对 verdict 零影响。 |
| **m1** | **通过** | 构造「炸板高+连板低」与「涨停低+环比负」同时成立：25 行（`broken_rate` 24×0.1+今日 0.5、`max_streak` 24×10+今日 1、`limit_up_count` 24×100+今日 10）→ `hits=['ebb_broken_streak','ebb_limit_up_drop','ice_point']`（**两条退潮子规则都在**），`axes.rule='ebb_broken_streak'`（**仍取第一条**），`verdict=退潮`，`score` 取第一条的 98。 |
| **m2** | **通过** | ① 源码扫描：`compute_sentiment` 内 5 处 `_mean_score([...])` 全部为分位项，**无 `1.0` 常数**。<br>② `_delta_percentile` 在历史环比样本不足时返回 `None`（构造 `limit_up_count` 非空值不连续 → 窗口内相邻环比仅 1 个 < 5 → 返回 `None`；直接调用同样返回 `None`）。<br>③ **不影响规则命中**：同数据下 `ebb_limit_up_drop` 仍在 `hits` 里，`score=88`（= 单指标 `_inv(p_limit_up)` 折算，期望值一致）。 |
| **m3 / m4** | **通过** | ① `axes_json` 实测含 `concentration_scope="sector_type"` 与 `rank_scope="sector_type"`（`sector_flow.py:213`、`:217`）。<br>② **排名确实按 `sector_type` 分组**（跨类型构造）：concept 组 `BK0002(20.0)=1 / BK0001(10.0)=2`，industry 组 `BK0100(0.5)=1`——全池混排口径下 `BK0100` 应为第 3；昨日排名同口径（`BK0002=1 / BK0001=2 / BK0100=1`）。<br>③ 集中度按组：同组各行同值；跨组用两组数据验证——第一组 concept=0.5 / industry=0.5（分子分母巧合相同），第二组 concept=0.5 / industry=0.25（**确实不同**），说明两组各算各的池子。 |
| **m5** | **通过** | ① `_load_history`（`sector_flow.py:262-279`）**只发 1 次** `kl_reader.sector_daily_range`（实测 `calls=[('2026-11-20','2026-12-11')]`）；历史不再逐日调 `sector_daily`（fake 在非当日日期直接抛 AssertionError，未触发）。<br>② `kl_reader.sector_daily_range`（`kl_reader.py:353-363`）**失败开放**：查询抛异常 → `[]`；`_duck_store()` 返回 `None` → `[]`。<br>③ **排序**：`query_between` 用 `order_by or column` → `ORDER BY trade_date ASC`；内存库乱序写入（12-11/12-09/12-10）实测返回 `['2026-12-09','2026-12-10','2026-12-11']` 升序；真实 1072 行亦升序。`sector_type` 过滤实测生效。 |
| **m6** | **通过** | 构造 `history` 两行**都缺 `trade_date`**（非空 list）→ `compute_sector_flow` 不抛，`evidence.history={'days':0,'max_days':10,'start':'','end':'2026-12-11'}`，`streak_days=None`（守卫已改为 `if history_series`，`sector_flow.py:231-233`）。 |
| **m7** | **通过** | `_latest_sector_rows`（`agents/tools/sentiment.py:235-253`）：每次调用**只发 1 次**区间查询（`_latest_sector_rows` 1 次、`get_sector_ranking` 1 次），`start=今天-20`、`end=今天`（实测 `('2026-11-23','2026-12-13')`）；只取最新交易日（构造的 12-09 旧日板块 `BK9` 未出现在输出里，首行 `交易日=2026-12-11`）。 |
| **m8** | **通过** | ① `get_money_flow()` **无参不抛**：返回「无法识别股票代码 ''，请提供 6 位代码或 sh./sz. 前缀代码。」+ 免责声明。<br>② **import 失败不抛**：把 `sys.modules['ChanAnalyse.DataAPI.mairui_fields']` 置 `None` 使 `from ... import` 抛 ImportError → 返回「暂无资金流数据（该股可能停牌或尚未采集）。」（import 与归一都已移入 `try`，`sentiment.py:167-180`）。 |
| **m9** | **通过** | ① `evidence.window_rows` 与窗口样本**一一对应**：`len(window_rows)==window.samples==axes.samples==60`，首行 `trade_date==window.start(2026-09-11)`、末行 `==2026-12-11`。<br>② **可离线复现**：只用 `window_rows` 重算 6 个指标分位 + `streak_pct_prev`，与 `axes.percentiles` / `axes.deltas` **全部一致（0 处不一致）**。<br>③ 体积：真实数据 `evidence_json` 序列化 11951 字节，列类型为 `JSONB`（`prediction_store.py:165`），无压力；`window_rows` 无其它消费方。 |

## 回归与验证（本人实跑）

| 项 | 结果 |
|---|---|
| `bash Script/ci_gate.sh` | **1374 passed / 243 skipped**（exit 0）。高于预期的 1327/242，因 HEAD 已合入 Phase 4（`45917d6` 自述「门禁 1374 passed」），与修复无关。 |
| 真 PG 子集（`TEST_PG_DSN=…` predictions + tasks + sentiment_tools + sentiment_sections + context_sections） | **233 passed / 0 skipped**（exit 0）。高于预期的 185，同样因 HEAD 含 Phase 4/7 新增用例。 |
| `PYTHONPATH=. .venv/Scripts/python.exe Debug/test_agent_tools.py` | **ALL PASS**（exit 0）。 |
| **回归 1：`hits` 出现同 verdict 多条后下游是否仍只消费第一条** | **无回归**。`axes.rule` / `verdict` / `score` 均取 `hits[0]`（实测 rule=`ebb_broken_streak`、verdict=退潮、score=98）。全仓 grep：读 `hits` 的只有 `WebAPI/predictions/notify.py:91`，且仅在 `kind == "sector_ebb"` 分支使用（Phase 4 自己的 kind）；`ebb.py` / `mainline.py` / `divergence.py` 只**写**自己的 `hits`（`list[str]`）。情绪的 `hits` 在工具层（`_format_sentiment`）与上下文段（`chan_structure._render_sentiment`）**均不被读取**。 |
| **回归 2：`sector_flow` 返回结构新增 `unchanged`** | **无回归**。实测返回 `{'persisted':0,'skipped':0,'unchanged':1,'backfilled':False}`，计数自洽；`WebAPI/tasks/eod.py` 的 `run_post_chain` 只把返回值交给 `task_manager.record`，**不解析也不校验任何键**（已读源码确认）。 |

# 新发现

| 严重度 | 位置 | 问题 | 建议 |
|---|---|---|---|
| **低** | `WebAPI/predictions/sentiment.py:178-197`（`_delta_percentile`） | 历史环比集合**包含今日自身**（`zip(values, values[1:])` 的最后一对就是今日环比），把分位**系统性抬高** `(n-k)/(n(n+1))`（k = 历史环比里 `<=` 今日环比的个数，n = 历史环比个数）。偏置在今日环比处于窗口**底部**时最大（约 `1/(n+1)`，实测含自身 `1/24≈0.0417` vs 排除自身 `0.0`），会让退潮的 `_inv` 幅度项偏弱；今日环比创新高时偏置为 0（两者都是 1.0）。与 M1 修复前同属「比较集自含」一类，但**只影响 `score`，不影响任何规则命中与 verdict**。<br>*(本行初稿曾写「创新高时分位恒 1.0、排除自身应为 23/24」，该说法**不成立**——复核后已更正为上面的机理。)* | 样本改用 `window[:-1]` 的环比（`deltas[:-1]`），与 M1 同口径。 |
| **低** | `WebAPI/predictions/sentiment.py:48-57` | `SENTIMENT_MIN_INDICATOR_SAMPLES`（及既有的 `SENTIMENT_WINDOW_DAYS` / `SENTIMENT_MIN_SAMPLES`）用裸 `int(os.environ.get(...))`：env 写错（如 `abc`）会在 **import 阶段抛 ValueError**，整个 WebAPI 进程起不来（子进程实测 returncode=1，`ValueError: invalid literal for int() with base 10: 'abc'`）。与同模块 `_env_float`「非法回退默认」的口径不一致。新常量沿用既有写法，**不是回归**，但 M2 自己新增了一个可崩点。 | 三个 int 常量统一走「非法回退默认」的 `_env_int`。 |
| 信息 | `WebAPI/signals/kl_reader.py:496-514`（`_query_series`） | `store = _duck_store()` 在 `try` **之外**：连接构造异常会向外抛，不满足「失败开放」。实测 `DuckStore.__init__` 对文件路径不开连接（只置 `_unavailable`），只有 import 失败等极端情况才会抛；`sector_flow.judge_and_persist` 无 try/except，最终由 `eod.run_post_chain` 的单步 try/except 兜住。属**既有模式**（所有读者共用），非本轮引入。 | 可把 `_duck_store()` 一并挪进 `try`。 |
| 信息 | `kl_reader.sector_daily_range` / `sector_flow._load_history` | 区间查询不带次级排序：单日版 `sector_daily` 按 `sector_code` 排序，而 `sector_daily_range` 只按 `trade_date` 排，同日多行顺序由 DB 决定 → `rank_prev` 在 `net_inflow` **并列**时的名次不保证稳定（`today_rows` 仍走 `sector_daily`，只有 `prev_rows` 受影响）。本机真实数据未见并列。 | 给 `sector_daily_range` 传 `order_by="trade_date, sector_code"`（`_order_clause` 支持逗号多列）。 |
| 信息 | 台账历史行 | M2 修复后 `percentiles.turnover_total` 由 `1.0` 变 `None`，但**已落库的历史行不会被自动重算**（只有同日重跑才会 UPDATE）；`turnover_total` 不参与规则、无下游消费方，故无需回补。 | 无需动作，仅记录。 |

# 无法验证

1. **生产 PG 真机跑 `sentiment_judge` / `sector_flow_judge`**：本轮只在真 PG 上跑测试用例，未在生产日终链路真跑 `upsert_kind` 写 `market_sentiment` / `sector_flow` 行（沿用上一轮的「无法验证」项，未新增证据）。
2. **通知路由**：`prediction.market_sentiment` / `prediction.sector_flow` 仍只登记路由、不群发（计划内中间态），端到端推送未验证。
3. **多日规模下的性能**：本机 `sector_daily` 只有 1 天 1072 行，m5/m7 的「1 次查询」在「10 天 × 1072 行」规模下的耗时与内存未实测。
4. **m7 的 20 天回看边界**：只验证了「20 天内多日 → 只取最新日」，未验证「停市超过 20 天」的极端情形（此时仍会误报「暂无板块资金数据」）；春节 11 天的原始动机已被 20 天覆盖，但未用真实长假数据复验。
5. **`sector_daily_range` 的 `sector_type` 过滤 + 多日**：用内存库（`:memory:`）验证，未在真实 DuckDB 文件上验证。
6. **区分度报告**：台账称「区分度报告已按新口径重算」，我只独立复算了**判定分布**（19/42/20/6/32/1），未复算那份 T+5/T+10 区分度报告本身；其样本量与显著性结论仍受上一轮「无法验证」约束。
7. **`main_retail_divergence`**：`_load_members` 恒返回 `{}`，口径仍无法验证（Phase 4/7 接线前恒为 `None`）。
8. **本轮未重审的范围**：按 scoped 要求，未复查 3.3–3.6 的其余既有结论（零 HTTP、失败开放、预算、免责、Schema 等），这些结论沿用上一轮报告。

# 修复记录（r2 之后）

> 按用户要求，对上面「新发现」的 4 项做了修复（**未提交**，工作树改动）。第 5 项信息项（历史行不重算）无需动作。

| 新发现 | 修复 | 位置 |
|---|---|---|
| 低：`_delta_percentile` 历史样本含今日自身 | 样本改为**不含今日行**：调用方传 `window[:-1]`，形参改名 `history` 并在 docstring 钉住契约（历史环比不含今日，偏置 `(n-k)/(n(n+1))` 已消除） | `WebAPI/predictions/sentiment.py`（`_delta_percentile` + `compute_sentiment` 调用点） |
| 低：整数门槛 env 写错崩 import | 新增 `_env_int`（非法值回退默认、**下限 1**），三个整数门槛改用它；下限 1 是因为 `window[-0:]` 等价于取整段序列 | `WebAPI/predictions/sentiment.py`（`_env_int` + 三个常量） |
| 信息：`_duck_store()` 在 try 外 | `_query_series` 与 `_query_table` 都把连接构造挪进 `try`（失败开放覆盖「拿不到 store」） | `WebAPI/signals/kl_reader.py` |
| 信息：`sector_daily_range` 无次级排序 | `_query_series` 增加 `order_by` 形参（缺省行为不变）；`sector_daily_range` 传 `order_by="trade_date, sector_code"`，同日多行次序稳定 → 并列净流入的排名可复现 | `WebAPI/signals/kl_reader.py` |

**新增回归用例（6 个）**

- `tests/WebAPI/predictions/test_sentiment.py`：`test_delta_percentile_excludes_today_own_delta`（底部情形应为 `0.0`，含自身会算成 `1/24`）、`test_delta_percentile_needs_enough_history`（样本不足 → `None`；足量 → 正常值）、`test_env_int_falls_back_on_invalid_value`（`abc` 回退默认、`0`/`-3` 夹到 1）。
- `tests/WebAPI/signals/test_kl_reader.py`：`test_readers_survive_store_construction_failure`（构造抛错 → 三个读者都返回 `[]`）、`test_sector_daily_range_orders_by_date_then_sector_code`（`order_by` 与 `sector_type` 过滤透传）。

**修复后复验（本人实跑）**

| 项 | 结果 |
|---|---|
| 修复专项验证脚本（11 项） | **11/11 PASS**：`env` 非法/越界不再崩 import（子进程 `returncode=0`、常量 `(5,1,1)`）；今日环比底部情形分位 `0.0`（含自身为 `0.0417`），与「只用 `window_rows[:-1]` 复算」一致；样本不足仍 `None` 且 `ebb_limit_up_drop` 仍命中；连接构造抛错 → `range/daily/series` 全 `[]`；`order_by='trade_date, sector_code'` 且真实 1072 行按 `(trade_date, sector_code)` 升序。 |
| **真实 120 日判定分布** | **与修复前完全一致**：样本不足 19 / 退潮 42 / 升温 20 / 高潮 6 / 不明确 32 / 冰点 1；升温 20 次、`cur > prev` 零违规。 |
| `sector_flow` 回归 | 仍只 1 次区间查询；跨类型分组排名不变（`BK0002=1 / BK0001=2 / BK0100=1`，昨日同口径）。 |
| `bash Script/ci_gate.sh` | **1382 passed / 243 skipped**（exit 0）。修复前为 1374/243，增量来自本次 6 个新用例 + 另一会话的并发改动。 |
| 真 PG 子集（predictions + tasks + sentiment_tools + sentiment_sections + context_sections + **signals**） | **305 passed / 0 skipped**（exit 0）。本轮额外把 `tests/WebAPI/signals` 纳入（上次 233 未含）。 |
| `PYTHONPATH=. Debug/test_agent_tools.py` | **ALL PASS**。 |

> ⚠️ 工作树里同时存在**另一会话的并发改动**（`WebAPI/incremental_engine.py`、`WebAPI/sector_structure_store.py`、`tests/WebAPI/test_bsp_context.py`，以及 `kl_reader.py` 里新增的 `money_flow_range`）——不是本次修复内容，也未提交。本次修复只落在 `WebAPI/predictions/sentiment.py`、`WebAPI/signals/kl_reader.py` 与两个测试文件；对方的 `money_flow_range` 按位置传 5 个参数，与新增的 `order_by` 形参兼容。

