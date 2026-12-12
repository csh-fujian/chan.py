# Phase 0 整分支 review

- 范围：`e0c1839..aba1bf9`（11 commits，26 文件，+1817 / -202）
- 独立验证：`.venv/Scripts/python.exe -m pytest tests/ -q` → **744 passed, 186 skipped**（与台账一致）；`tests/DataAPI/` 13 个用例（验收要求 ≥12）；工作树干净，未改动任何代码
- 核对约束：`CChan`/`CBiList`/`CSegListChan`/`CZSList`/`CBSPointList` **零改动**（diff 未触及）；`kline` 主键未动；无 DDL 变更；`user_role` 无法伪造（`runner._call_tool` 按签名注入并过滤 LLM 伪造参数，两个新工具签名与 schema 均不含该参数，且有测试断言）；测试不触网不连 PG

---

## Strengths

**T1–T3 数据层安全网是真测试，不是 mock 剧场**
`tests/DataAPI/test_kline_store.py:186-253` 四个用例全部走真实 DuckDB 文件：`test_upsert_then_query_roundtrip` 写完**换只读实例重开**才断言（证明落盘而非连接内可见），并故意乱序写入验证读回升序；`_COLUMNS` 按字面复制而非 import（列序被改时测试能红）。`tests/DataAPI/test_expected_latest_time_key.py:84-99` 连默认 30 分钟发布延迟与 `lag_minutes=0` 两条路径都钉住了。`tests/DataAPI/test_validate.py:342` 用真实 `CKLine_Unit` 构造断言 `ErrCode.KL_DATA_INVALID`。这批测试是本次换源最值钱的资产。

**T4 的窗口查询顺带消掉了一处 SQL 拼接**
`ChanAnalyse/DataAPI/KLineStore.py:263-293` 用 `QUALIFY ROW_NUMBER() OVER (PARTITION BY code ...)` + 参数化 `IN (?,?,...)` 一次取回每 code 最近 n 根。旧实现（`stock_store` 原 1518-1575）除了全表搬运，还有 `", ".join(f"'{c}'" for c in codes)` 与 `f"WHERE code = '{code_val}'"` 两处字符串插值——新实现把这两处一并参数化了。性能与安全同时改善，且 `_get_latest_close_from_duckdb` 签名与返回结构未变（`portfolio/service.py:557,693` 无感）。

**T5 的 6 处替换守卫完整，没有引入「只读退化成建库」**
`KLineStore.__init__:156-158` 在 `read_only=True` 且文件不存在时会**回退为读写并建库**——这是只读路径最危险的隐式行为。6 处替换全部保留了 `os.path.exists` 前置守卫（`chan_service.py:182`、`monitor_store.py:412`、`routers/stocks.py:49`、`kl_reader._store():36-46`），因此该回退路径一次都没被触发。`kl_reader.py:36-46` 还专门写了注释说明为什么不能省这个守卫——这类「解释为什么」的注释比代码本身更值钱。

**T7 的 fix round 1 是整个分支技术含量最高的一处**
review 抓到的 `bsp_type` 语义错配是**静默谎报数据**：schema 宣传 `2B/3S`，而 `signal_event.type` 存原始枚举（`2/2s/3a/3b/1p`），`e.type = '2B'` 永远 0 行，LLM 会得出「这类买点历史无数据」的错误结论。修复（`signal_outcome.py:78-93` + `signal_store.py:896-903`）复用 `bsp_store.resolve_bsp_type` 做标签→枚举集+方向翻译，并用 `e.type = ANY(%s)`；`tests/WebAPI/test_signal_outcome_tool.py:1073,1081` 直接断言 `params == [5, "bsp", ["2"], "buy"]` 与 `[3, "bsp", ["3a","3b"], "sell"]`——**断言 SQL 参数而非只断言输出文本**，这是正确的测试粒度。我另核了 `adapters.py:184` 确认 bsp 的 `direction` 确实是 `buy`/`sell`，方向约束不会误杀。

**T9 的回归基线做了变异验证**
`tests/WebAPI/test_context_sections.py:554-557` 特意放两根带 Task 6 字段的 K 线（一根齐全、一根只有成交额），台账记录「删掉 `_fmt_kline` 字段循环后回归转红」——说明基线真的钉住了行为而不是恰好通过。时间戳改用 `_fmt_ts` 插值后 `TZ=UTC`/`TZ=EST5` 均绿，消除了 CI 时区绑定。

**失败开放与「缺失即 None」在新增路径上守住了**
`_serialize_klines`（`serializer.py:123-126`）只在 `value is not None` 时写键，绝不写 `0`；`_fmt_kline`（`chan_structure.py:62-72`）逐字段 `k.get(key)` 判空后才拼。`query_signal_outcome` / `get_multi_level_structure` / `outcome_summary` 三层的异常都收敛成一句提示或 `None`，不外抛。

**Review Focus #1（锁窗口读失败→返回旧数据）确实被解决了**
`chan_service._query_kline_meta:174-195` 现在走 `KLineStore` 的 30×0.2s 自旋；`kline_last_timestamp`（`:222-231`）与 `kline_available`（`:199-217`）外层 try/except 保留，自旋超时后退化为 `None`/失败开放，而不是抛错让缓存返回旧数据。`system.py:123-131` 的 doctor 探测也顺带受益（灌数期间不再误报 `ok=false`）。

---

## Issues

### Critical (Must Fix)

无。分支没有引入会破坏生产正确性的缺陷。

### Important (Should Fix)

**I-1 · `routers/stocks.py:43,54` — `stocks_status` 从「快速失败」变成「最长 6.3s 阻塞事件循环」**

```python
@router.get("/status")
async def stocks_status():        # ← async 端点
    ...
    with KLineStore(DUCKDB_PATH, read_only=True) as store:   # ← 内部自旋 30×0.2s
```

改造前裸 `duckdb.connect` 撞锁**立即抛异常**（毫秒级返回降级值）；改造后会在事件循环里同步自旋最长 ~6.3s。灌数持锁窗口内这会冻结整个 worker 的所有并发请求——而 T5 的目标恰恰是「灌数期间只读路径不抛错」，现在变成了「不抛错但把整个进程卡住」，收益被抵消了一半。

同一仓库已有正确范式：`routers/system.py:312-314` 的 `/doctor` 用 `await asyncio.to_thread(_build_doctor_report)` 包裹同样的阻塞 DuckDB 探测。修法两行：

```python
async def stocks_status():
    return await asyncio.to_thread(_stocks_status_sync)
```

**I-2 · `agents/tools/multi_level.py:47-66` + `registry.py:251-259` — `periods` 无上限，一次工具调用可触发 N 次全量缠论计算**

`get_serialized_chan`（`chan_service.py:269-281`）只**写**缓存（`get_chan_cache().set(...)`）从不**读**缓存，每次调用都是一次完整 `CChan` 计算；`main.py:159-161` 的注释给出量级：「22 种形态检测让全量计算涨到 10~15 秒」。`get_multi_level_structure` 逐周期串行调用它，因此：

- 3 个周期 ≈ 30-45s，占掉 agent 整轮 180s 预算（`pipeline.py:170` `_DEFAULT_LLM_TIMEOUT = 180.0`）的 1/4；
- schema 的 `periods` 是 `{"type":"array","items":{"type":"string"}}`，**没有 `maxItems`**，LLM 传 12 个周期（`PERIOD_MAP` 恰好有 12 个键）就是 12 次全量计算，必然撞 `runner.py:371-378` 的工具超时并让整轮 agent 以 `stop_loop=True` 收尾；
- 无去重：`["1d","D"]` 都映射到 `K_DAY`，会算两遍同一个东西。

修法：`periods` 加 `maxItems: 4`（或 5）并在工具内硬校验 + 按 `KL_TYPE` 去重 + 超限时直接返回引导提示。顺带值得让 `get_serialized_chan` 读一次 `chan_stable_prefix` 缓存（多周期联立场景下命中率不低）。

**I-3 · `agents/registry.py:40-78` — 两个 agent 的系统提示词没随新工具更新，免责声明也只活在工具输出里**

`_STRUCTURE_PROMPT` 的「工作步骤」第 2 步只写 `调用 get_chan_structure(code, period)`；`_MARKET_PROMPT` 只列 `query_recent_bsp` / `query_recent_patterns`。四个新注册的工具在提示词里**一次都没出现**。而验收标准明确要求「问『这类买点历史表现如何』，Agent 能调 `query_signal_outcome` 并引用真实胜率」——这依赖 LLM 主动选工具，提示词里一套写死的「工作步骤」会显著降低触发率。

同时，措辞红线的「必须附免责声明」目前只靠 `signal_outcome.py:19` 的工具输出文本承载；`_DISCIPLINE`（`registry.py:33-37`）只禁了「买入/卖出建议 / 承诺收益或胜率 / 仓位指令」，**没有要求把免责声明带进最终回答**。模型完全可以引用胜率后省掉声明。

修法：两个 prompt 各加一行工具说明（`query_signal_outcome`：用户问历史表现/胜率时调用，引用时必须带上「历史统计，不构成投资建议」；`get_multi_level_structure`：用户要求跨级别联立时调用），并在 `_DISCIPLINE` 补一条「引用历史统计时必须附免责声明」。

**I-4 · `serializer.py:123-126` — 每根 K 线多 2 个 float 键，`/api/klines` 全量响应与缓存体积一起涨**

T6 的范围扩展（写进 `serializer._serialize_klines`）是合理的——不加键 LLM 就拿不到成交额。但 `_serialize_klines` 的产物经 `serialize_chan:336` 进入 `klines` 字段，而 `/api/klines`（`main.py:104,216`）**整段返回它**并写入 `get_chan_cache`。LLM 上下文只取最后 `CTX_KLINES = 20` 根，却让全部 N 根都背上 `turnover` / `turnover_rate` 两个键。按日线 2000-3000 根估，每响应多出约 100-200KB JSON（5m 级别更可观），且缓存里驻留同样多的额外对象。前端确认无引用（T6 review 已核），这部分纯属净成本。

修法（二选一）：在 `/api/klines` 组装响应时 `pop` 掉这两个键；或给 `serialize_chan` 加 `with_trade_metrics: bool = False`，仅 agent 链路传 `True`。后者更干净，但前者改动面更小。

**I-5 · `Debug/test_agent_tools.py:142,146,174` — 仓库内的 agent 注册表冒烟脚本现在是红的（已实测复现）**

```
[FAIL] 注册表 5 键与工具元数据: structure 工具白名单不符
1 个测试失败: 注册表 5 键与工具元数据
```

三处断言写死了旧白名单：`AGENTS["structure"].tools == ["search_stock", "get_chan_structure"]`、`AGENTS["market"].tools == [...]`、`set(registry.TOOL_SPECS) == expected_tools`。T7/T8 各加了两个工具，断言全部过期。该文件不在 `pytest.ini` 的 `testpaths=tests` 范围内，所以 744 全绿掩盖了它——但它仍是仓库里唯一覆盖「TOOL_SPECS 只暴露业务参数（无 `user_role`）」的手工脚本，现在跑一次就失败。修法是三行字面量更新。台账已把它列为「待整分支 review 后统一修」，此处判定为合并前必修（见下方分诊）。

### Minor (Nice to Have)

1. **`chan_structure.py:143-160` — 预算机制在实践中是空转的，Review Focus #4 未真正满足。** `budget = sum(section.budget_tokens for section in ordered)`：总预算等于各段预算之和，而每段的文本从不被自己的 `budget_tokens` 约束。后果有二：(a) 注册一个新段会让总预算同步变大，于是「按优先级裁剪」永远不会发生——`test_over_budget_truncates_by_priority` 之所以能红，是因为它构造的三段都只超「总和」而不超各自预算；(b) 若某一段单独超过总和（`_fmt_kline` 未取整的长 float 可让 K 线段突破 2000 字符），`used + len(text) > budget` 在首段就成立 → `blocks` 为空 → `build_structure_context` 返回空串，**整段上下文消失**（fail-closed，与该函数「取数失败静默返回空串」的失败开放语义相反）。建议：每段按自己的 `budget_tokens` 截断（超限截断而非丢弃），并把总预算作为独立常量。

2. **`monitor_store.py:797-818` — `get_aggregate_profit_series` 从「一次连接跑完循环」变成「每个已完成监控开一次连接」。** `KLineStore.execute()` 每次调用都 `self._open()` 开合短连接，循环体里每 item 一次。监控数量上去后是 O(N) 次文件打开，且灌数持锁时每开一次都可能自旋。建议改成一次 `IN (...)` 查询或用 `store._open()` 拿一条连接跑完循环。

3. **`KLineStore.py:218-221` — `execute` 的 docstring 仍写「供测试/诊断用」，但它现在是 6 处生产读路径的入口。** docstring 与实际用途脱节，会误导后来者以为生产不该用。建议改成「任意只读 SQL 的统一入口（生产读路径与诊断共用）」。

4. **`signal_store.py:872-911` — `outcome_summary` 不过滤 `e.status`，与同模块 `pending_events:765` 的 `e.status = 'active'` 不一致。** `invalidated`（来源不再产出该信号）的历史结果仍计入胜率。我认为**当前行为更可能是对的**——只统计「重算后仍存活」的信号会引入幸存者偏差、虚高胜率——但这个取舍没写在 docstring 里，而它直接决定 LLM 报给用户的数字口径。请在 docstring 明确写清「含 invalidated：历史真实发生过的信号都算，避免幸存者偏差」。

5. **`signal_outcome.py:78-93` — `_resolve_type_filter` 不做大小写归一。** `DIRECTIONAL_LABELS`（`bsp_store.py:28-47`）键全大写，传入 `2b`/`3s` 落到 `return [bsp_type], None` → 精确匹配 `type='2b'` → 0 行 → 「暂无历史统计数据」。不会静默返回全量（已核 `resolve_bsp_type` 兜底是 `[bsp_type]`），但小写标签会得到误导性的「无数据」。schema 描述写的是大写，LLM 大概率不会犯，但工具也可能被前端/企微直接调用。

6. **`registry.py:251-259` — `periods` 描述词表少列 1h/D/W/M。** 实际校验用 `PERIOD_MAP`（`chan_service.py:28-41`，12 个键），描述只列了 9 个。不一致会让 LLM 少用合法别名；`bsp_type` 描述同样漏了 `PZ-B/PZ-S/L2B/L2S`。

7. **`multi_level.py:24-28` — 截断是字符级前缀，可能把最后一个周期切成半截。** 测试 `test_result_within_8000_chars` 只断言「靠后的周期被裁掉」，没断言「不出现半个周期块」。建议按 `\n【周期 ` 边界回退到上一个完整块。

8. **`multi_level.py:47-63` — `code`/`periods` 非字符串时抛 `AttributeError`/`TypeError`，偏离失败开放风格。** `periods` 是 str 时已归一为列表（`:57-58`，好），但 `periods=[123]` 会走到 `str(period).strip()` 侥幸不炸，`code=123` 则在 `(code or "").strip()` 直接 `AttributeError`。runner 会兜住（`runner.py:421-424` 转成工具错误），但工具自身的失败开放约定没贯彻。

9. **`chan_structure.py:62-72` — 成交额/换手率浮点未取整。** `turnover=123456789.12345678` 会原样渲染，既占 token 又可能撞 I-1 之外的预算问题。`signal_outcome` 侧已有 `_pct` 统一 `:.2f`，此处应对齐。

10. **`chan_structure.py:144` — 段标题「一、最近K线（OHLC 摘要）:」现在含 V/额/换手。** 标题与内容不再一致；且 `CTX_KLINES=20` 未变（计划要求，确认守住）。

11. **`chan_service.py:174-195` — 每次 `/api/klines` 请求调两次 `_query_kline_meta`**（`kline_last_timestamp` 一次、`kline_available` 一次），各开一次连接、各自可能自旋。合并成一次查询并把 `(n, latest)` 一起返回即可省一半锁等待。

12. **`monitor_store.py:1140` — `_enrich_with_real_time_pnl` 仍用 `", ".join(f"'{c}'" for c in codes)` 拼 SQL。** 这是**分支前既有**的注入面（`codes` 来自监控台账，非用户输入，实际风险低），但本次改造恰好动了这个函数却没顺手参数化。`stock_store` 的同类拼接已被 T4 消掉，这里留着会形成不一致。

13. **`tests/DataAPI/conftest.py` 与 `tests/WebAPI/conftest.py` — `tmp_db_path` 完全重复定义**（15 行逐字相同）。`tests/` 下若有根 `conftest.py` 可上提；否则在两个包里留一份也说得过去，但建议至少注明为何不能共享。

14. **`KLineStore.latest_bars` 缺直接单测**（T4 review 已记）。目前只被 `test_stock_latest_close.py` 间接覆盖；`n` 参数未做校验（`n<=0` 返回空 dict，无报错）。

15. **`signal_outcome.py:97-101` — `kind` 不做白名单校验。** 任意字符串都会拼进 `e.kind = %s`，靠 0 行返回「暂无历史统计数据」。行为可接受，但一条显式校验 + 引导提示会更清楚（schema 已枚举四种）。

16. **`chan_structure.py:143-160` — 类型检查在 try 块外。** `section.render(ctx)` 的返回值若非 `str`（例如返回 `bytes`），`len(text)` 之后 `"\n".join(blocks)` 才会炸，且炸在 `_collect_sections` 之外。渲染本身在 try 内（好），但返回值校验不在。

17. **`tests/WebAPI/test_context_sections.py:484-487` — `_HEAD` 字面量与生产 `chan_structure.py:171-174` 的 head 重复**，且 `_EXPECTED` 里又内联了一份完整 head。生产改文案时测试不会定向失败，只会被整条 diff 淹没。

18. **`tests/WebAPI/test_context_sections.py:492-494` — `_fmt_ts` 自身格式回归不再被基线捕获**（T9 fix round 1 的固有取舍）。若 `_fmt_ts` 的格式串被改，基线会跟着变、测试仍绿。可补一条独立断言钉住 `_fmt_ts` 的输出格式。

---

## Deferred Minor 分诊

| # | 项 | 判定 | 理由 |
|---|---|---|---|
| 1 | T7 `_resolve_type_filter` 不做大小写归一（`kind` 非字符串已修） | **合并后** | 不会静默返回错数据（已核兜底是精确匹配→0 行→「暂无」），schema 写的是大写、LLM 走 schema。归一化是 1 行，顺手可做但不阻塞 |
| 2 | T8 `code`/`periods` 非字符串抛 TypeError | **合并后** | runner 已把工具异常收敛成工具错误（`runner.py:421-424`），不会 500；偏离的是「工具自身失败开放」的风格约定，不是可用性缺陷 |
| 3 | T8 截断是字符级前缀 | **合并后** | 8000 上限守住了（已核 `_fit` 数学正确），最坏结果是多周期输出尾部出现半个块，LLM 仍能读懂前几个完整周期 |
| 4 | T8 TOOL_SPECS 词表少列 1h/D/W/M | **合并后** | 少列的是**别名**，列出的 9 个全部合法；只会让 LLM 少用几种写法，不会产生错数据 |
| 5 | T9 `budget_tokens` 不约束自身段 / 首段超预算返回空串 | **合并前建议修** | 见 Minor #1：这不是「边界未测」而是**机制在实践中不生效**（总预算 = 各段之和 → 永远不会按优先级裁剪），直接对应 Review Focus #4；且首段超预算时整段上下文消失是 fail-closed，与函数既有语义相反。改动局限在 `_collect_sections` 内部 + 一条新测试 |
| 6 | T9 类型检查在 try 外 | **合并后** | 渲染函数返回非 str 属于注册者违约，`ContextSection` 是内部 API、注册点单一 |
| 7 | T9 预算边界（恰好等于预算）与空 SECTIONS 未测 | **合并后** | `>` 与 `>=` 的差别在当前「预算恒不生效」的实现下没有行为差异；若按 #5 修了预算语义，再补这两个用例 |
| 8 | T9 中文序号烘焙在 render 里（「注册即可加段」略夸大） | **合并后** | 现状是「注册即可加段，但序号要自己写」。文档措辞问题，不影响功能 |
| 9 | T9 预算统计漏算 join 的 `\n` | **合并后** | 每段 1 个字符的误差，对 4400 字符预算可忽略；且预算机制本身待修（#5），修时一并处理 |
| 10 | T6 段标题「OHLC 摘要」已含 V/额/换手 | **合并后** | 纯文案；改标题会动到 T9 的逐字回归基线，反而要重跑一遍变异验证，不划算 |
| 11 | T6 键名字面量在渲染层重复 | **合并后** | `_fmt_kline` 的 `("额","turnover")` 元组与 `serializer` 的 `DATA_FIELD` 常量各写一次；只有两处，抽公共常量收益低于成本 |
| 12 | T6 浮点未取整 | **合并后** | 见 Minor #9；真实影响是 token 与可读性，不是正确性 |
| 13 | T5 `kl_reader._store()` 在 try 外 | **合并后** | 窄口径：只有 `KLineStore` import 失败会逃逸，而 duckdb 是硬依赖（`KLineStore` 顶部无条件 `import duckdb`）。实际不可达 |
| 14 | T5 `stocks_status` async 端点内自旋阻塞事件循环 | **合并前必修** | 见 I-1：这是**本次改造引入的行为回归**（改造前撞锁立即失败，改造后冻结 worker 最长 6.3s），且同仓库已有 `asyncio.to_thread` 范式（`system.py:314`），两行可修 |
| 15 | T4 `tests/WebAPI/conftest.py` 与 `tests/DataAPI/conftest.py` 重复 | **合并后** | 见 Minor #13 |
| 16 | T4 `DUCKDB_PATH` 提升为模块级 | **合并后** | T4 review 已确认无现有测试依赖 `config.DUCKDB_PATH` 打补丁；我另核 `test_kline_readonly_lock.py:808` 打的是 `config.DUCKDB_PATH` 而 `stock_store` 打的是 `stock_store.DUCKDB_PATH`，两条路径都可用 |
| 17 | T9 concern `Debug/test_agent_tools.py` 白名单断言过期 | **合并前必修** | 见 I-5：**已实测复现失败**（`[FAIL] 注册表 5 键与工具元数据`）。它是仓库里唯一手工覆盖「TOOL_SPECS 不含 `user_role`」的脚本，留红会让下一个人以为注册表坏了。修法是三处字面量 |

**合并前必修 3 条**：I-1（async 阻塞）、I-5（红脚本）、Minor #5 / deferred #5（预算机制不生效 + fail-closed）。其余 14 条 deferred 均可合并后处理。

---

## Recommendations

1. **先修 3 条必修**（合计约 15 行 + 1 条新测试），再合并。I-1 与 I-5 是机械修复；预算机制（#5）建议按「每段按自身预算截断 + 总预算独立常量」重写 `_collect_sections`，顺便补上 deferred #7 的两个边界用例。
2. **I-2（`periods` 无上限）与 I-3（prompt 未更新）建议同批处理**：前者是资源/超时风险，后者直接决定两个新工具会不会被 LLM 真的用起来——只做 I-2 不做 I-3，等于工具可用但没人调；只做 I-3 不做 I-2，等于工具被调起来就超时。两者都改完再验收「问『这类买点历史表现如何』」这条标准更有意义。
3. **I-4（`/api/klines` 体积）** 建议在 Phase 1 换源前一并处理：换源后 K 线根数会变（麦蕊补齐分钟级历史），届时这个成本会放大。现在给 `serialize_chan` 加个开关成本最低。
4. **Phase 1 换源前值得补的两项**：
   - `get_serialized_chan` 读一次 `chan_stable_prefix` 缓存（当前只写不读），多周期联立与单股问答都会受益；
   - `outcome_summary` 的 `e.status` 口径在 docstring 定死（见 Minor #4），否则换源后历史统计的口径变更会很难追溯。
5. **测试策略上值得固化的两条做法**（本分支已经做对了，建议写进 CLAUDE.md 或测试约定）：
   - 涉及 SQL 语义的工具测试，断言**参数列表**而非只断言输出文本（`test_signal_outcome_tool.py:1073` 是范例）；
   - 回归基线要做**变异验证**（删掉被保护的行为后测试必须转红），否则基线只是恰好通过。
6. **`Debug/` 下的手工脚本建议纳入 CI**（哪怕只是 `pytest --collect-only` 之外的一个 `python Debug/test_agent_tools.py` 步骤）。本次 I-5 之所以要等到整分支 review 才被发现，正是因为它在 `testpaths=tests` 之外。

---

## Assessment

**Ready to merge?** With fixes

**Reasoning:** 9 个任务全部落地且与计划一致，744 passed / 186 skipped 独立复现通过，关键约束（不改缠论计算逻辑、PK 不动、`user_role` 不可伪造、失败开放、缺失用 `None`）逐条核对无违例，T7 的标签翻译修复是实打实消掉了一个静默谎报数据的 bug。阻塞项只有 3 条且都是小改动：`stocks_status` 从快速失败退化为最长 6.3s 阻塞事件循环（本次引入的回归）、`Debug/test_agent_tools.py` 已实测转红、上下文预算机制因「总预算 = 各段之和」而实际不生效且首段超预算时 fail-closed；另有 `periods` 无上限与 prompt 未更新两项建议同批处理，否则新工具可能「注册了但不会被用 / 一用就超时」。
