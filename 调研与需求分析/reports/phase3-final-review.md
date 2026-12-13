# Phase 3 Task 3.3–3.6 整阶段 review

> 审查范围：`954ebf3`(3.3) / `cda43ab`(3.4) / `b1e7dea`(3.5) / `26d0c76`(3.6) / `4efc58f`(测试修正) / **`bdafff9`(3.4+3.6 修复，审查期间由并行会话提交到 main，已纳入)**。
> 文件正文以当前工作树（HEAD=`bdafff9`）为准。`eod._iso_date`、`kinds.institution_proxy.evaluable=True`、`kl_reader.institution_seats` 属并行会话 `821755c`（Phase 6.2），**非 Phase 3**，未计入本轮 finding。
> 审查方式：只读。未修改任何代码文件，未 `git add/commit/stash/checkout`。

# 结论

**需修复后再合并**——情绪「升温」判定存在可复现的口径缺陷（连板高度**持平**被判为「分位上升」，120 日实测 24 次升温中 4 次误判），且台账里已持久化一个由单样本算出的无意义分位（`percentiles.turnover_total = 1.0`）。其余为 Minor，不阻塞。

# Critical

无。

# Major

| 编号 | file:line | 问题 | 修复建议 | 证据 |
|---|---|---|---|---|
| **M1** | `WebAPI/predictions/sentiment.py:218-230`（配合 `:306-313`） | `streak_pct_prev`（昨日分位）与 `p_streak`（今日分位）**分母不一致**：前者用 `prev_window = window[:-1]`（N-1 行，不含今日），后者用 `window`（N 行，含今日）。两者各自都包含自身那一天的观测，导致 `p_streak > streak_pct_prev` 存在约 `1/N` 的系统性上偏——**连板高度完全持平也会被判为「分位上升」**，进而触发「升温」。 | 把昨日分位放到**同一窗口**里算：`_percentile(all_window_values, prev_streak)`（分母与今日一致）；或直接用原始值比较 `current_streak > prev_streak`（更符合「连板高度上升」的语义，且不受窗口滚动影响）。 | ① 合成数据（`max_streak` 3→3 持平）：`p_streak=0.6538` vs `streak_pct_prev=0.6400` → 判定上升，`verdict=升温`。<br>② 真实 120 日数据逐日重算：**升温共 24 次，其中 4 次是持平误判**——`2026-08-14`(5→5)、`2026-11-26`(5→5)、`2026-12-03`(6→6)、`2026-12-08`(4→4)。<br>③ 代数验证：持平时候选值 `c` 满足 `(c+1)/N > c/(N-1)` ⟺ `c < N-1`，即除「昨日值恰为窗口最大值」外**恒成立**。 |
| **M2** | `WebAPI/predictions/sentiment.py:197-208` | 分位门槛只检查**窗口行数** `samples >= SENTIMENT_MIN_SAMPLES`，不检查**该指标的有效样本数** `indicator_samples[col]`。指标只有 1 个有效值时，`<=` 计数口径下分位恒为 `1.0`。 | 增加单指标最小有效样本门槛（例如 `indicator_samples[col] >= max(5, SENTIMENT_MIN_SAMPLES // 4)`），不足则该指标分位写 `None`（沿用「缺失显式 None，不硬给」的既有口径）。 | 实测 2026-12-11 当日：`percentiles.turnover_total = 1.0` 而 `indicator_samples.turnover_total = 1`（`market_daily` 120 行里 `turnover_total` 只有 1 天非空）。该值已随 `axes_json` 落进台账，违反「`axes_json` 可解释」。<br>**当前未污染 verdict**：`turnover_total` 不参与任何规则；`seal_ratio_mean`（高潮规则的必要条件）实测有效样本 45–50，够用。风险在回补早期「窗口 20+ 行但 seal 只有 1–2 个有效值」时——此时 `p_seal` 恒为 1.0，高潮会被单指标触发。 |

# Minor

| 编号 | file:line | 问题 | 修复建议 | 证据 |
|---|---|---|---|---|
| m1 | `WebAPI/predictions/sentiment.py:282-297` | 退潮的两条子规则用 `if / elif`，两条同时成立时 `hits` 只记第一条。计划要求「`axes_json.hits` 里列出**全部命中项**（不隐藏冲突）」，同 verdict 内的冲突被隐藏了。 | 改成两个独立 `if`（两条都 append），`axes["rule"]` 仍取优先级最高那条。 | 代码 `:282` `if ...` / `:290` `elif ...`。两条子规则判据无互斥关系（炸板率+连板低 vs 涨停低+环比负），可同时成立。 |
| m2 | `WebAPI/predictions/sentiment.py:295`、`:318` | `score` 里混入常数 `1.0` 充当「环比条件已满足」的吻合度，使 `score` 不是纯数据驱动，不同规则之间的 score 不可横向比较。 | 环比条件改为用实际幅度折算（例如 `min(1.0, abs(delta)/窗口内 delta 的分位)`），或至少在 `axes_json` 里标出哪些项是常数。 | `:295` `_mean_score([_inv(p_limit_up), 1.0])`、`:318` `_mean_score([_inv(p_broken), 1.0])`。 |
| m3 | `WebAPI/predictions/sector_flow.py:123-133` + `:334-339` | `concentration` 按 `sector_type` 分组（计划原文是「全市场净流入绝对值之和」），且**同组的值被写进该组每一个板块的 `axes_json.concentration`**。键名易被下游（Phase 4 主线）误读为「该板块集中度」。台账「本轮偏离与裁定」6 条里**未记录**这一改动。 | 键名改为 `group_concentration` 并在 `axes_json` 里带 `concentration_scope`；或按计划改成全市场口径。台账补记偏离。 | 实测 1072 行：`concept` 组 576 行**同值** `0.022896…`、`csrc_industry` 组 496 行**同值** `0.084767…`。 |
| m4 | `WebAPI/predictions/sector_flow.py:340-341` | `rank_today` / `rank_prev` 跨 `sector_type` 混排（1072 行混合排名），与 `concentration` 的分组口径不一致——同一行里「集中度按组、排名按全池」。 | 排名也按 `sector_type` 分组，或在 `axes_json` 里标明排名池范围。 | `_rank_map(today_rows)` 直接吃全部 `today_rows`，未按 `sector_type` 分组；`concentration_by_type` 则按组。 |
| m5 | `WebAPI/predictions/sector_flow.py:257-271` | `_load_history` 逐**日历日**最多 21 次调 `kl_reader.sector_daily()`，每次新开一个只读 DuckDB 连接（`kl_reader._duck_store()` 每次构造新 `DuckStore`）。数据稀疏时全是空跑。 | 改为一次区间查询后按 `trade_date` 分组（例如给 `kl_reader` 加 `sector_daily_range(start, end)`，或用既有 `_query_series("sector_daily", "trade_date", start, end)`），把 21 次连接降到 1 次。 | 实测只有 1 天 `sector_daily` 时：`_load_history` 返回 0 天截面，仍空跑 21 次查询、耗时 **1.68s**；整个 `judge_and_persist` 0.96s。 |
| m6 | `WebAPI/predictions/sector_flow.py:226-228` | `evidence["history"]["start"]` 的守卫条件写成 `if history`，而不是 `if _series_of(history)`。若 `history` 非空但行都缺 `trade_date`，`_series_of` 返回 `[]` → `IndexError` 冒泡出 `judge_and_persist`（该函数无 try/except）。当前数据不会触发，属潜在崩溃。 | 守卫改成 `if _series_of(history)`（先取一次 `series = _series_of(history)` 复用，同时省掉 `:224`/`:226` 两次重复计算）。 | `:224` `len(_series_of(history))`、`:226-228` 三元条件用 `if history`。`kl_reader.sector_daily` 当前必带 `trade_date`，故为潜在而非现存缺陷。 |
| m7 | `WebAPI/agents/tools/sentiment.py:230-237` | `_latest_sector_rows` 只回看 **10 个日历日**。长假后首个交易日、当日快照尚未落库时，距上一交易日可超过 10 天，会误报「暂无板块资金数据」。 | 回看 20 天；或更稳：给 `kl_reader` 加 `sector_daily_latest_date()`（`SELECT max(trade_date)`），一次查询定位，顺带把最多 10 次连接降到 1 次。 | 2024 春节：最后交易日 2/8、复市 2/19，间隔 **11 个日历日** > 10。当前数据（`sector_daily` 仅 2026-12-11，今天 2026-12-13）恰好落在窗口内，实跑正常：`交易日=2026-12-11`、1072 行。 |
| m8 | `WebAPI/agents/tools/sentiment.py:167-176` | ① `code` 无默认值，LLM 漏传时 `get_money_flow()` 抛 `TypeError`；② `from ChanAnalyse.DataAPI.mairui_fields import normalize_stock_code` 在 `try` 之外，import 失败会抛 `ImportError`。两者都违反「永不抛异常」的工具契约（`runner._call_tool` 会兜住，但工具层契约破了，且会计入「同类工具异常」计数）。 | `code: str = ""` 并在空值时返回引导文案；把 import 挪进 `try`，失败时返回「暂无资金流数据」。 | 签名 `def get_money_flow(code: str, days: int = 5)`（`:167`）、import 在 `:172` 的 `try`（`:177`）之前。`normalize_stock_code` 本身健壮：实测 `None`/`''`/`600519`/`['x']`/`5.0` 均不抛。 |
| m9 | `WebAPI/predictions/sentiment.py:250-265` | `evidence_json` 只存**当日**原始行 + 窗口起止/样本数/指标清单，未存窗口内其他日的原始值。`market_daily` 若日后被回补或修正，历史分位无法离线复现，只能重查。 | 符合计划字面要求（「当日原始行 + 窗口起止日期 + 样本数 + 参与计算的指标清单」），但若要真正满足「能还原当时看到的数」，建议把窗口内各日的参与列一并存下（60 行 × 6 列，体积可接受）。 | `:250-265` 的 `evidence` 结构；`:261` `indicators_used`、`:262-264` `indicators_missing`。 |

# 已核对无问题

| 约束 | 核对方式 / 结果 |
|---|---|
| **3.3 不写死绝对阈值** | `test_no_absolute_thresholds_in_module`（`tests/WebAPI/predictions/test_sentiment.py:228-235`）正则扫源码，断言 6 个指标列名后不跟 `>=/<=/==/>/<` + 数字。规则常数全部集中在 `sentiment.py:61-68` 且可 env 覆盖（`_env_float` 非法值回退默认）。**无问题**。 |
| **3.3 缺失指标跳过而非当 0** | `_num()`（`:119-129`）对 `None`/非法/NaN 一律返回 `None`；`_percentile`（`:132-136`）`current is None` 直接返回 `None`；分位样本用列表推导过滤 `None`。`test_missing_indicator_is_skipped_not_zero` 断言 `seal_ratio_mean` 全 `None` 时分位为 `None`、其余规则照常、`indicators_missing` 记录在案。实测 2026-07-29 / 08-14 / 12-07 三天 `p_seal=None` 仍正常产出「升温」。**无问题**。 |
| **3.3 样本门槛** | `samples < SENTIMENT_MIN_SAMPLES` → `verdict="样本不足"`、`score=None`、`qual=None`，且 `axes_json` 照实记录 `samples` 与当日指标（`:267-270`）。`test_insufficient_samples_yields_sample_insufficient` 断言。**无问题**（单指标门槛缺失见 M2）。 |
| **3.3 score/qual 自洽** | `_GRADES` 实测为**降序** `[(80,很强),(60,较强),(40,一般),(20,偏弱),(0,很弱)]`，`_quality`（`:139-146`）遍历取首个 `score >= lower` 正确；`score=None` → `qual=None`（不编档）。实测 100→很强、75→较强、40→一般、10→很弱。`score` 落在 0~100（`_mean_score` `int(round(mean*100))`），`qual` 2 字 < `VARCHAR(16)`。**无问题**。 |
| **3.3 evidence_json 可还原** | 含 `scope="market"`、`trade_date`、`raw`（当日原始行）、`window{start,end,samples,max_days,min_samples}`、`indicators_used`、`indicators_missing`。实测当日原始行 `json.dumps` 通过（DuckStore 返回原生 `int`/`float`/`str`，无 numpy 类型）。**符合计划**（窗口内其他日未存，见 m9）。 |
| **3.3 读取失败既无 event 也无 sync_state** | `_load_inputs`（`:101-115`）当日行空或序列空即返回 `None`，`judge_and_persist`（`:389-395`）在调 `upsert_kind` **之前**早退。`test_upstream_failure_writes_nothing` / `test_empty_series_writes_nothing` 断言 `upsert_kind` 零调用；`test_upstream_failure_leaves_no_pg_rows`（`4efc58f` 补了先建表）在真 PG 上断言 `prediction_event` 与 `prediction_sync_state` **均为 0 行**。**无问题**。 |
| **3.3 判定是市场级** | `axes_json.scope` 与 `evidence_json.scope` 均为 `"market"`，`target_type="market"`；`chan_structure._render_sentiment` 首行写明「市场级环境变量，不是个股买卖信号」，`tools/sentiment._format_sentiment` 写明「不是涨跌预测，也不是个股买卖信号」。**无问题**。 |
| **3.4 streak_days / streak_capped 语义** | `streak_days`（`:101-120`）：序列 < 2 天 → `(None, False)`；今日净流入缺失 → `(None, False)`；今日 ≤ 0 → `(0, False)`；一路正到窗口起点 → 计数照实报 + `capped=True`。实测 1 天数据下 `streak_days=None`、`streak_capped=False`——**符合「不得用 0 或 1 冒充」**。 |
| **3.4 concentration 分母为 0** | `concentration`（`:123-133`）`denominator <= 0` → `None`；无正流入 → `None`。**无问题**（分组口径见 m3）。 |
| **3.4 members=None 时行仍写** | `_load_members`（`:297-305`）返回 `{}` → `members=None` → `main_retail_divergence=None`，板块行照写。实测 1072 行全部产出，`main_retail_divergence` 全 `None`。`test_row_written_even_when_divergence_missing` 覆盖。**无问题**。 |
| **3.4 rank_change 方向** | `rank_prev - rank_today`（`:213-217`）：名次变好（数值变小）→ 正值，语义正确；任一缺失 → `None`。实测 1 天数据下 `rank_today=82` / `rank_prev=None` / `rank_change=None`。**无问题**。 |
| **3.4 零 HTTP** | `sector_flow.py` 全模块不 import 任何 mairui/东财客户端；`test_no_per_stock_http_calls` monkeypatch `MairuiClient.get` 断言零调用。**无问题**。 |
| **3.4 失败开放** | `judge_and_persist`（`:318-321`）当日无板块行 → 零计数 + 不写任何行；`upsert_kind` 返回 `persisted=False` → `{"persisted":0,"skipped":len(predictions),"unchanged":0}`（`bdafff9` 修的正是这个分支）。**无问题**。 |
| **3.5 默认 6 段逐字不变** | `build_structure_context`（`:380-395`）仅在 `extra_sections` 非空时才 `ctx = dict(data)` 并 `sections = [*SECTIONS, *extra_sections]`；**模块级 `SECTIONS` 未被改动**。`test_default_output_unchanged_without_extra_sections` + Phase 0 的 `test_default_sections_match_current_output` 均绿。**无问题**。 |
| **3.5 TOTAL_BUDGET_CHARS=4400 不被放大** | `TOTAL_BUDGET_CHARS`（`:33`）未改；`_collect_sections`（`:309-356`）遍历逻辑未改（排序 `reverse=True` + 超预算 `break`）；`OPTIONAL_SECTIONS` priority=5（`:279-282`）低于结构段最低的 `bsp`=10 → 预算紧张时先丢新段。`test_new_sections_have_lowest_priority` + `test_six_plus_two_fits_within_total_budget`（断言 `len(context) < TOTAL_BUDGET_CHARS`）均绿。**无问题**。 |
| **3.5 prefetch 失败只丢键** | `:384-393` 两个预取各自 `try/except`，失败只 `log.exception`、不写键 → `render` 取不到返回 `None` → 整段跳过。`test_missing_prefetch_key_skips_section` / `test_section_raising_is_skipped` 覆盖。**无问题**。 |
| **3.5 get_chan_structure 传段 / multi_level 不传** | `get_chan_structure`（`:432-435`）传 `OPTIONAL_SECTIONS`；`multi_level.py:50` 与 `routers/qa.py:135` 都只调 `build_structure_context(code, period)` 不传。**取舍合理**：情绪是市场级、资金流是个股级，4 个周期重复 4 次只会挤占 8000 字符上限并挤掉结构段；台账偏离裁定 #5 已记录。**无问题**。 |
| **3.5 与 WebQA 的边界** | `routers/qa.py:135` 不传 `extra_sections`，单股问答体积不膨胀。**无问题**。 |
| **3.6 四张表注册一致** | `TOOL_SPECS` / `TOOL_FUNCS` / `AGENTS[market|structure].tools` / `TOOL_MIN_ROLE`（均 viewer）+ prompt（`_STRUCTURE_PROMPT` 第 4 步、`_MARKET_PROMPT` 第 3/4 步、`_DISCIPLINE` 新增一条）+ `Debug/test_agent_tools.py` 白名单与 `TOOL_MIN_ROLE` 断言。实测冒烟 `ALL PASS`。**无问题**。 |
| **3.6 Schema 不暴露 user_role** | 三个工具的 `parameters.properties` 均无 `user_role`；`runner._call_tool`（`:209-220`）按签名过滤并只注入 `user_role`。`test_user_role_absent_from_schema_properties` 覆盖。**无问题**。 |
| **3.6 Schema 参数名与签名一致** | `bdafff9` 把 `date_text` 改为 `date`，并补 `test_market_sentiment_schema_exposes_date_param` 用 `inspect.signature` 钉住。**已修复**。 |
| **3.6 ≤ 8000 字符** | `_fit`（`:42-51`）：`room = 8000 - len(DISCLAIMER) - 2`，输出 `cut + "…\n" + DISCLAIMER` 恰好 ≤ 8000；`cut` 为空时只返回声明。`test_result_within_8000_chars` 用 60 行超长板块名 + `limit=50` 实测通过。**无问题**。 |
| **3.6 免责与禁词** | `_fit` 无条件追加 `DISCLAIMER`（实测为「证据充分度，不构成投资建议」）；`test_output_has_disclaimer_and_no_advice_words` 断言三个工具输出均含免责且不含「推荐买入/满仓/必涨/建议买入/建议卖出」。**无问题**。 |
| **3.6 date/days/kind 校验** | `date` 走 `_DATE_RE`（`^\d{4}-\d{2}-\d{2}$`），非法返回引导文案不抛；`days` `int()` 失败回退 5、夹到 1~60（实测 999→60、0→20）；`kind` 不在 `_SECTOR_KINDS` 返回引导文案；`limit` 夹到 1~50。`code` 走 `normalize_stock_code`，非法返回引导文案。**无问题**（缺参/import 见 m8）。 |
| **3.6 异常路径不抛** | `get_market_sentiment` / `get_money_flow`（读库段）/ `get_sector_ranking` 都有 `try/except` + `log.exception` + 返回「暂无……」文案。`test_reader_exception_returns_text_not_exception`（DuckDB locked）与 `test_pg_down_returns_text_not_exception` 均绿。**无问题**（除 m8）。 |
| **台账 upsert_kind 的 backfilled 语义** | `prediction_store.upsert_kind`（`:352-398`）：无 `prediction_sync_state` 行且本批非空 → 本批全标 `backfilled=True` 并写状态行；读取失败路径**在调 `upsert_kind` 之前就早退**，故不会留下状态行。`ON CONFLICT DO UPDATE` 不覆盖 `backfilled` 列。**无问题**。 |
| **同日重复运行幂等** | `_insert_rows`（`:269-294`）的 `WHERE ... IS DISTINCT FROM` 保证内容未变时不 UPDATE、不推进 `last_seen_at`、`fetched` 为空 → `added=[]`/`updated=0`/`persisted=True`。`sector_flow` 用 `unchanged` 区分「跑成功但无需改」（`bdafff9` 修的正是这个）。实测 1072 行重跑返回 `{"persisted":0,"skipped":0,"unchanged":1072}`。**无问题**。 |
| **invalidated 复活** | `ON CONFLICT ... DO UPDATE SET status = CASE WHEN status='invalidated' THEN 'active' ...`，且 `WHERE` 含 `OR prediction_event.status = 'invalidated'` 保证该分支会触发。`invalidate_missing` 不写 `closed_at`，故复活后无残留时间戳。**无问题**。 |
| **eod.POST_STEPS 插入顺序** | `sentiment_judge`（`:89`）在 `market_snapshot`（`:87`）之后、`market_review`（`:107`）之前；`sector_flow_judge`（`:97`）在 `sector_snapshot`（`:90`）与 `money_flow_snapshot`（`:92`）之后。**符合计划**。 |
| **eod 单步失败隔离** | `run_post_chain`（`:415-422`）逐步 `try/except` → `log.exception` + `_notify_failure`，不中断后续。**无问题**。 |
| **数据口径：1 日 sector_daily 下的行为** | 实测 `judge_and_persist('2026-12-11')` 产出 1072 行：`streak_days=None`、`streak_capped=False`、`rank_prev=None`、`rank_change=None`、`score=None`、`qual=None`、`main_retail_divergence=None`；`evidence.history.days=1`。**全部是正确行为，不是缺陷**。 |
| **数据口径：120 日 market_daily 下的行为** | 最早 19 天 `verdict="样本不足"`（`samples < 20`），是正确中间态。区分度报告各状态样本数与逐日重算一致（退潮 42 / 升温 24 / 不明确 28 / 样本不足 19 / 高潮 6 / 冰点 1）。**无问题**。 |
| **验证脚本不写库、样本 < 30 只报样本数** | `Script/validate_sentiment.py` 全文只 `Path(args.out).write_text(...)`（`:222`），无 `upsert`/`commit`/`INSERT`；`MIN_SAMPLES = 30`（`:39`），`:165-167` 低于门槛时只打样本数。**无问题**。 |
| **测试全量复跑** | `bash Script/ci_gate.sh` → **1322 passed / 242 skipped**；`TEST_PG_DSN=… pytest tests/WebAPI -q` → **1185 passed / 0 skipped**（294s）；`PYTHONPATH=. python Debug/test_agent_tools.py` → **ALL PASS**；重点子集（`predictions` + `test_sentiment_sections` + `test_sentiment_tools` + `test_context_sections` + `tasks`）→ **160 passed / 20 skipped**。**全部与交付声明一致（且因 `bdafff9`/`821755c` 新增用例而略高于声明的 1311/1161）**。 |

# 无法验证

1. **生产环境真机跑 `sentiment_judge` / `sector_flow_judge`**：需 `PG_DSN` + 当日快照落库后的真实日终链路。本轮只在临时 PG schema + 真实 DuckDB 只读数据上验证了纯函数与落账调用（用假 `upsert_kind` 捕获），**未在生产 PG 上真跑 `upsert_kind` 写 `market_sentiment` / `sector_flow` 行**。
2. **通知路由**：计划明确「本任务只登记在 `kinds.py`，不写 `route_store.DEFAULT_ROUTES`」（Phase 4 Task 4.5 统一接入），故 `prediction.market_sentiment` / `prediction.sector_flow` 目前 `get_route` 返回 `enabled=False`——**这是计划内的中间态，但意味着判定结果当前不会推送**，本轮无法验证端到端通知。
3. **生产数据规模下的性能**：`_load_history` 的 21 次连接成本（m5）与 `get_sector_ranking` 的 10 次连接（m7）只在「1 天 sector_daily」的稀疏场景实测过；`sector_daily` 积累到 10 天后 `_load_history` 会提前 `break`，成本反而下降。**未在 10 天 × 1072 行的规模下实测**。
4. **`multi_level` 在 4 周期下的实际字符数**：已确认它不传 `extra_sections`，但未实测「4 周期 × 6 段」是否触及 8000 字符上限（属 Phase 0 既有行为，非本轮引入）。
5. **`get_serialized_chan` 对 6 位代码的行为**（用于判断 m3 的缓解是否成立）：实测 `sh.000001` 正常（8775 根 K 线）、`000001` 抛 `IndexError`——即未归一的 6 位代码在结构阶段就会失败，`_prefetch_money_flow` 根本不会执行。**但这只在本机 DuckDB 上验证过 3 个代码**，未穷举；因此「上下文段未归一代码」这一不一致仍按 Minor 记录而非判定为无问题。
6. **情绪判定的统计区分度**：退潮 T+5 n=41 / T+10 n=38 刚过 30 的门槛，结论（-0.38% / -0.86%，上涨占比 39%）**样本量偏小且未做显著性检验**；高潮 6 / 冰点 1 / 升温 16–18 远低于门槛。区分度只能作为「未发现明显反例」，不能作为判定规则有效性的证据。本轮无法用更多历史数据验证（`market_daily` 回补上限约 120 交易日）。
7. **`main_retail_divergence` 的实际口径**：`_load_members` 恒返回 `{}`，该字段在 Phase 4/7 接线前永远是 `None`。本轮无法验证其计算口径（`main > 0 and retail < 0` 的占比）在真实成分股上是否合理。
