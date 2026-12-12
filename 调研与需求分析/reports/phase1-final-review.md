# Phase 1 整分支 review

- **范围**：`bdbebf0..25d985c`（24 提交，45 文件，+13,488 / −5,410）
- **工作区**：`E:/CodingWork/01csh/chan.py/.worktrees/phase1-mairui`（分支 `phase1-mairui`）
- **评审方式**：只读。读计划/台账/全部新增与改动源码；`git diff`/`git log`/`git grep`；实跑全量测试（`904 passed / 212 skipped in 9.55s`，与台账一致）。未修改任何代码，未改动 git 状态。
- **约束核对**：计算层 `CChan`/`CBiList`/`CSegListChan`/`CZSList`/`CBSPointList` 零改动 ✅；`kline` 主键未动 ✅；证书未出现在任何受跟踪文件（`git grep` 无 UUID 形态串，`文件夹记录/lisence.md` 已被 `.gitignore:51` 覆盖）✅；测试不触网、集成用例由 `MAIRUI_LICENCE` 门控默认 skip ✅；DDL 变更均先改 `_ensure_tables()`（`KLineStore._LAZY_DDL`、`stock_store._STOCK_COLUMN_ALTERS`、`trade_calendar._DDL_STATEMENTS`）✅；日线 QFQ → 麦蕊 `fr`（等比）✅、分钟级只有 `n`/落库 `NONE` ✅。

## Strengths

1. **口径隔离做得干净且可验证**。`CEnum.autype_for()` 单一真源（`ChanAnalyse/Common/CEnum.py:120-127`），计算侧 7 处入口（`chan_service:163/191`、`incremental_engine:82/318-330`、`bsp_store:706/778`、`vol_breakout:71`、`bsp_reader:121`、`market_close:68`、重算路由 `_resolve_autype`）全部经它；`fetch_current_prices` 进一步按 autype 分组查询，避免「一页混 D+30m」时整页写死 QFQ。子级别 L1 独立解析 `sub_autype`（`incremental_engine:328-330`）是这次最容易漏、也最容易被漏掉的一处，改对了。
2. **T10 的两个 Critical 修得扎实**。`f`（价差减法）→ `fr`（等比）有实测证据（000002 1997 年 `f` 给出 −8.5；`fr` 25 采样点最大偏差 0.2497%；000001 行数 5121→8496）；股池从「按接口顺序截断」改为「旧池保留 + 板块配额等距抽样」（`gen_stock_list.py:select_pool`），并加了「单一交易所即中止」的自检。
3. **失败开放的边界划分清楚**。传输层 `MairuiError` 上抛（让 `fetch_with_retry`/连续失败统计真正生效），行级坏行/停牌/未走完周月逐行跳过（`MairuiAPI.py:522-555`）。T7 review 抓出的「内层吞异常导致外层重试成死代码」被修掉，并在测试里断言了真实 3 次调用与退避序列。
4. **`--full` 防误删**（`download_kl.py:361-372, 448-453, 467`）把「一次网络故障抹掉全部历史」从入口清库推迟到首个有效分块之后，方向正确。
5. **日历越界回归被当作 Critical 处理**（T9）。`MairuiCalendar.is_session/date_to_session` 上界抛 `ValueError` 镜像 `exchange_calendars`，`expected_latest_time_key` 越界返回 `None`（照常请求）、`push_scheduler` 越界按工作日兜底——避免了「2027 起日线灌数对已追平标的永久静默停摆」这类最难发现的回归。
6. **测试密度与隔离度好**。新增 137 个单测（client 11 / api 17 / bar_filter 12 / calendar 26 / time_semantics 11 / download_kl_source 19 / intraday 11 / ingest_config 9 / autype 9 / meta_sync 12），全部 monkeypatch HTTP、写 `tmp_path`、PG 由 `TEST_PG_DSN` 门控；集成用例 24 个默认 skip。实跑全绿。
7. **T12 的数据迁移有备份与审计**（pg_dump + copybin + manifest + 审计 CSV），且如实记录「worktree 无分钟线 → catch_up 扫描 0 键」。
8. 文档与实现同步到位：`01-麦蕊接口能力全景.md` 把 `f` 的负价/口径差异写进了接口速查表，后续 agent 不太可能再踩。

## Issues

### Critical (Must Fix)

**C-1｜`catch_up` 会在 DuckDB 迁移前把分钟级 QFQ 结论重新写回 PG，静默撤销 T12；且合并操作顺序只存在于未跟踪文件里**

- 位置：`WebAPI/incremental_engine.py:559`（`SELECT code, kl_type, autype ... GROUP BY 1,2,3`）、`:609`（`autype = autype_db if autype_db in AUTYPE.__members__ else None`）、`:385-400`（`recompute_stock` 按传入 autype 落库）；台账 `.superpowers/sdd/2026-12-12-phase1-数据接入底座/progress.md:375-381`。
- 问题：`list_stale_keys` 的键直接来自 DuckDB 的 `kline.autype`。合并后主树 DuckDB 仍是 334,020 行分钟级 `QFQ`，于是这些键会被 `catch_up` 原样交给 `recompute_stock(code, period, autype="QFQ")`，重新写出 `bsp_index` / `chan_structure` / `chan_snapshot` / `recompute_cursor` / `pattern_signal` 的分钟级 QFQ 行——正是 T12 刚删掉的 5,843 条。触发路径不需要任何异常操作：配置面板的「批量同步」按钮（`routers/chan_config.py:306` 等价 `catch_up(force=True)`）或 CLI `catch_up` 先于 `Script/migrate_minute_autype.py` 执行即可。
- 为什么重要：T12 的全部价值就是「迁移后不出现 QFQ+NONE 重复分钟买卖点」。当前没有任何代码级守卫阻止它被撤销；唯一防线是一份操作顺序说明，而 `.superpowers/` **不在 git 跟踪范围内**（`git ls-files .superpowers` 为空），worktree 清理后这份 runbook、T12 的 SQL 与备份 manifest 都会消失。
- 怎么修（两条都便宜）：
  1. 在 `recompute_stock`（或 `list_stale_keys`）加守卫：分钟级（`kl_type.value < K_DAY.value`）且 `autype != "NONE"` 时 `log.error` 并跳过（返回 `None`/不计入 stale），让「迁移前误跑」变成可见的告警而不是静默写回；
  2. 把「合并后正式操作顺序」（迁移 DuckDB → 灌分钟线 → catch-up → 清 `chan_stable_prefix` 14 条 → 生产 PG 备份后同类清理）与 T12 的清理 SQL 落到**受跟踪**文档或合并提交说明里，别只留在台账。

### Important (Should Fix)

**I-1｜`MairuiAPI` 的周/月归一与「未走完」过滤仍直连 `exchange_calendars`，与 T9 的 PG 日历形成双真源；2027 边界约 3 周后就会触发**

- 位置：`ChanAnalyse/DataAPI/MairuiAPI.py:163-179`（`_get_calendar` 只 `xcals.get_calendar("XSHG")`）、`:258-268`、`:274-293`、`:301-332`、`:335-354`。
- 问题：T9 已把麦蕊日历落 PG 并作为 `IngestUtil.get_calendar()` 主源，但适配器没用它。后果有三层：(a) XSHG 预计算止于 2026-12-31，2027-01 起的周/月 bar 会走 `calendar_coverage_after` 分支**保留原始周日/月末**，time_key 落在非交易日；(b) 同一时期 `_completed_session` 抛错被吞 → `as_of=None` → **未走完的周/月不再被过滤**（T6 要解决的问题整体回归）；(c) 两套日历可能对同一日给出不同判定（灌数侧用 PG 日历判「本应最新」，适配器侧用 XSHG 判「是否走完」），不一致时会出现「灌数认为该有、适配器却丢掉」或反之。今天是 2026-12-13，(a)(b) 在约 3 周后成为现实。
- 为什么重要：这是本次换源唯一还没收口的口径问题，且时间窗口就在眼前；`01` 文档与台账都把它记为「残余风险」，但代码层面完全没缓解。
- 怎么修：让 `MairuiAPI._get_calendar()` 先试 `trade_calendar.get_mairui_calendar()`（PG，麦蕊当年+上年，接口公布 2027 后自动延伸），失败再退回 `exchange_calendars`；两者都不可用时保持现有 fail-open。同时把「周期内无交易日」与「日历不可用」拆开（见 I-4）。

**I-2｜`--full` + mairui：首块成功后已清空全表，后续分块空/失败不再有任何告警，静默留下历史空洞**

- 位置：`Data/download_kl.py:361-372`（`pending_full_clear`）、`:422-437`（空分块只在 `refresh` 分支告警）、`:448-453`（首个有效分块清空全表）。
- 问题：`full` 模式下 `refresh=False`，因此「麦蕊返回空结果（可能失败开放）」那条 warning 只在区间重刷时打印。全量模式下首块清空之后，第 2..N 块若因非数组响应/全行被过滤而返回空，代码直接 `continue`——旧历史已删、新数据没写，且**一条日志都没有**。同理，首块之后任一分块抛 `MairuiError` 会让 `ingest` 中断，此时库内只剩首块数据。
- 为什么重要：T7 的 I-1 修复把「一次故障抹掉全部历史」收窄到了「首块成功后仍可能丢后半段」，方向对但没到底；当前形态是**静默**数据丢失，且现有测试只覆盖了「全空不清」与「首块成功即清」两种（`tests/DataAPI/test_download_kl_source.py:375-410`），恰好没覆盖这条。
- 怎么修：全量模式下对空分块同样 `log.warning`（与 refresh 分支同文案），并统计「清空后未写入的分块数」；在函数末尾若 `pending_full_clear` 已解除但存在空/失败分块，输出一条汇总告警（最好把 `ingest` 的返回值/ stats 里带上 `empty_chunks`）。更稳的做法是先把所有分块拉进内存、全部成功后再清空+写入（代价是内存，但 `--full` 本就是人工低频操作）。

**I-3｜HFQ 仍映射麦蕊 `b`（价差减法），与 QFQ 刚修掉的是同一类缺陷，且示例配置与 Debug 脚本仍在用 HFQ**

- 位置：`ChanAnalyse/DataAPI/MairuiAPI.py:61-65`（`AUTYPE.HFQ: "b"`，注释自承「`b`/`br` 的 HFQ 口径尚未做等价性验证」）、`:423-429`；`Data/ingest_config.example.json` 含 `K_DAY/HFQ` 条目；`Debug/bsp3_backfill_ladder.py:137` 默认 `--autypes QFQ HFQ`。
- 问题：既然已实测确认 `f`=价差减法、`fr`=等比前复权，而 BaoStock `adjustflag=1` 是等比后复权，那么 `b` 极可能同样不是等比口径。后复权不会像前复权那样出现负价，因此 `validate()` 的 0 价防线**不会**报错——口径错配会完全静默地进入结构计算。
- 为什么重要：分支刚花大力气把 QFQ 的口径纠正并验证（最大偏差 0.2497%），同一映射表里紧挨着的 HFQ 却留着未验证的旧值，且仍有可达路径。属于「修了一半的同类缺陷」。
- 怎么修：二选一——(a) 用与 QFQ 相同的方法实测 `br` vs BaoStock `adjustflag=1`（5 只 × 4 个年份），通过则改映射为 `br`；(b) 在 `_dividend_for` 对 `AUTYPE.HFQ` 显式抛错（"麦蕊 HFQ 口径未验证，请用 --source baostock"），把静默错配变成响亮失败。推荐 (a)，(b) 作为验证前的过渡。

**I-4｜周期内零交易日时，适配器把「自然周周日/月末」的原始 bar 照常 yield，产出幻影周/月 bar**

- 位置：`ChanAnalyse/DataAPI/MairuiAPI.py:267-293`（`last is None` → `calendar_empty_period` 告警后 `return time`，保留原始日期）、`:335-354`（`_is_unfinished_period_bar` 在 `last is None` 时返回 `False`，不过滤）。
- 问题：代码把三种语义不同的情况合并成同一个 fail-open：(1) 日历不可用（应保留）、(2) 日期超出日历覆盖（应保留并告警）、(3) **日历可用且该周期确实没有任何交易日**（应丢弃）。第 (3) 种在 A 股每年都会出现（春节/国庆整周休市）。此时项目约定是「无交易日 = 缺口」（BaoStock 路径如此，停牌 bar 也按此丢弃），但麦蕊路径会入库一根 time_key 落在周日/月末的 bar。
- 为什么重要：多出一根非交易日的周/月 bar 会改变包含关系处理与笔/缺口判定，属于「结构随源变」的隐性来源，而 T11 的验收只核对了「101 根周线全落最后交易日」，没有覆盖零交易日周。
- 怎么修：在 `get_kl_data` 的周/月分支区分三种情况——日历可用且周期内无 session 时**丢弃该 bar**（与停牌一致，记 debug/warning）；只有日历不可用/越界才 fail-open 保留。补一个「整周休市」用例（现有 `test_mairui_bar_filter.py` 有长假 fail-open 用例，需改成「日历可用 → 丢弃」）。

**I-5｜双层重试叠加未处理：单个分块最坏 4×4=16 次请求、约 175s 退避 + 80s 超时，连续失败阈值 10 → 一次故障可空转 40 分钟并持续对限频接口加压**

- 位置：`ChanAnalyse/DataAPI/mairui_client.py:38-40`（内层 3 次，5/10/20s）、`:151-209`（循环）；`Data/download_kl.py:72`（`DEFAULT_RETRY_ATTEMPTS=3`）、`:226-262`（外层 3 次，5/10/20s）、`:550-565`（`ABORT_AFTER=10`）。
- 问题：台账把它记为 deferred minor，但量级不小：内层已对 103/429/503/网络异常退避重试，外层再整体重试一遍，且每次外层重试前 `relogin_mairui` 重建客户端（重置限速状态）。麦蕊 FAQ 明确「单 IP 多线程/连续快速请求返回 503」，放大请求数恰好增加触发 103/429 的概率；10 连败才中止，按最坏每分块 ~4 分钟估算，单次故障要 40 分钟以上才停。
- 为什么重要：这是限频接口上最典型的「重试放大」反模式，且与 Global Constraint「不高并发、必须退避」的精神相悖。
- 怎么修：给 `MairuiClient` 加 `retries` 构造参数，`fetch_with_retry` 走 mairui 时把内层设为 0（或 1），只保留外层的退避与连续失败统计；`relogin_mairui` 在无证书轮换需求时不必每次重建（保留 `do_close/do_init` 但仅在证书变化时生效即可）。补一条断言「mairui 单分块最坏请求数 ≤ 4」的测试。

**I-6｜永久性请求异常分支用 `raise error from exc` 保留了原始 requests 异常，异常链里带含证书的完整 URL**

- 位置：`ChanAnalyse/DataAPI/mairui_client.py:176-192`（`raise error from exc`）。
- 问题：可重试分支只 `continue`、最后 `raise last_error`（无 `__cause__`），脱敏是完整的；但永久错误分支（`MissingSchema`/`InvalidURL`/`URLRequired`/`InvalidHeader`）用 `raise ... from exc` 挂上了原始异常，而 requests 这类异常的消息里包含**完整 URL**（licence 就在 path 上）。单股模式下 `main()` 没有包 `ingest` 的 try/except，异常会一路冒到解释器，打印「The above exception was the direct cause of…」——证书随之进入 stderr/日志。
- 为什么重要：约束写的是「证书绝不写入代码、日志、测试断言或任何受 git 跟踪的文件」，属硬约束。当前不构成已发生的泄露（`git grep` 已确认受跟踪文件干净），但这是一条真实的泄露路径，且修复成本是一个词。
- 怎么修：改成 `raise error from None`（或自定义 `__suppress_context__`），并补一个用例：构造 `MissingSchema`、捕获后断言 `str(exc.__cause__ or "")` 与 traceback 文本中不含 licence。

### Minor (Nice to Have)

- **M-1**｜`ChanAnalyse/DataAPI/MairuiAPI.py:23-24`：模块 docstring 仍写「停牌 bar（`sf=1` 或 `v=0` 且 `a=0`）默认丢弃」，缺 T6 Ruling 的「双 0 仅日线及以上」限定，与同文件 `:357-369` 的实现直接矛盾。**建议合并前顺手改**（两行），否则下一个人会按 docstring 把分钟级零成交 bar 重新丢掉。
- **M-2**｜`MairuiAPI.py:105-109`：`_num` 对 `v`/`a` 不可解析会抛异常并中断整个分块（价格字段却是行级跳过）。一次脏 `v` 会让整块失败并触发 I-5 的 16 次重试。建议与价格一致：行级跳过 + warning。
- **M-3**｜`MairuiAPI.py:112-121`：`_price` 只判 `> 0`，`float("inf")` 会被接受（`validate()` 也只拦 `<= 0`），理论上可入库 inf 价。建议加 `math.isfinite`。
- **M-4**｜`mairui_client.py:29-30`：模块导入即把 `urllib3`/`urllib3.connectionpool`/`urllib3.util.retry` 三个 logger 固定到 INFO，是进程级副作用，会连带压掉 WebAPI 其它 HTTP 调用的 DEBUG 日志。安全动机正确，建议改为在 `MairuiClient.__init__` 内设置并加注释（或用 `logging.Filter` 只脱敏不降级）。
- **M-5**｜`mairui_client.py:146-147`：实例锁在**整个重试循环**（含 5/10/20s 退避）内持有。类级共享客户端（`MairuiAPI.py:473, 610-615`）意味着一个慢重试会把同进程其它调用全部串行阻塞最多 35s。符合「不高并发」约束，但建议在 docstring 写明这个代价。
- **M-6**｜`mairui_client.py:222-263`：非 JSON 响应分支（nginx 404 HTML / 302 页）没有测试；`_extract_known_code` 用「正文以 3 位数字开头」判定错误码，对正文恰为数字串的响应有误判可能（当前 `_KNOWN_CODES` 白名单把风险压得很低）。
- **M-7**｜`Data/download_kl.py:267-273`：`detect_gaps` docstring 仍写「exchange_calendars 的 XSHG 起点约 2006-11-07」，换源后日历起点由 PG 数据决定（`EARLIEST_BACKFILL_YEAR=2005`），描述已过时。
- **M-8**｜`Data/gen_stock_list.py:65-71, 76`：`_LEGACY_POOL`（40 只硬编码）与 `_UNAVAILABLE_CODES = {"sz.301639"}` 写死在代码里。前者可接受（已注释来源），后者会随数据源恢复而静默过期，建议加日期注释 + 定期复核。
- **M-9**｜`tests/integration/licence_util.py:29-40`：硬编码 `E:/CodingWork/01csh/...` 绝对路径（本机专用），换机器/换用户即失效。已有 `MAIRUI_LICENCE` 环境变量优先，影响有限。
- **M-10**｜`WebAPI/update-mac.sql` 未同步（只有 `init.sql` + `update-win.sql` 补了 `stock` 新列与 `trade_calendar` 两表）。macOS 部署路径会缺变更记录（实际建表仍由 `_ensure_tables()` 惰性完成，不影响功能）。
- **M-11**｜`调研与需求分析/plans/2026-12-12-phase1-数据接入底座.md:36` 仍写「`AUTYPE.QFQ`→`f`」，与实现的 `fr` 矛盾（`01-麦蕊接口能力全景.md` 已更正）。计划是历史文档，但建议在开头加一行「已被 T10 fix round 1 修订：QFQ 用 `fr`」的更正注记，防止后续 agent 按计划「修回去」。
- **M-12**｜`Data/intraday_poll.py:176-186`：`poll_once` 把 `--source` 原样写进 `kline.source`，`akshare` 不在 `IngestUtil.SUPPORTED_SOURCES` 内，列值域出现了第二套约定。建议在 `IngestUtil` 加注释或在 `kline.source` 侧定义独立值域。
- **M-13**｜`WebAPI/meta_sync.py:874-886`：模块级 `_mairui_client` 从不 `close()`（进程内复用，可接受），但与 `CMairui.do_close()` 的生命周期约定不一致。
- **M-14**｜`Script/migrate_minute_autype.py:46-54`：`MINUTE_KL_TYPES` 未含 `K_1S`…`K_30S` 秒级，而 docstring 声称「对未来数据同样成立」。秒级当前无数据，但要么补全要么把 docstring 收窄。
- **M-15**｜`WebAPI/incremental_engine.py:385`：`recompute_stock` 把 `_period_vocab(period)` 提到了 `PG_DSN` 检查之前，未配 PG 时非法 period 的异常类型从 `RuntimeError` 变成 `ValueError`（行为变化，无测试）。
- **M-16**｜`WebAPI/bsp_store.py:241, 610, 630` 与 `WebAPI/signals/adapters.py:101-116`：`get_chan_structure`/`get_snapshot` 默认 `autype="QFQ"`，`bsp_stop_target` 在未传 `_structure` 时会走这个默认值。当前生产调用都显式传 autype（`_bsp_row` 走 `(code, kl_type, autype)` 缓存键），属死路径，但迁移后一旦有人直接调用，分钟级会静默取不到结构。建议把默认值改成 `None` + 按级别解析。
- **M-17**｜`WebAPI/strategy_engines/scheduler.py:37`（`DEFAULT_AUTYPE="QFQ"`）与引擎协议默认值：当前契约是日线（`DEFAULT_KL_TYPE_DB="K_DAY"`），默认正确；但若将来加分钟级引擎，这里是现成的坑，建议加一行「仅日线」的断言或注释。

## Deferred Minor 分诊

台账里的 deferred / out-of-scope 逐条判断：

| 来源 | 项 | 判断 |
|---|---|---|
| T1 | 模块 docstring 未提只读缺列兜底；`_select_columns` 只特判 `source`；每条 query 多一次 `PRAGMA` | **可合并后处理**。功能正确（旧库只读返回 `source=None` 已实测），性能影响可忽略；下次加列时一并把兜底泛化 |
| T3 | 非 JSON 分支无测试 / FakeSession 丢弃 url+params / 107 无测试 / Session 无 close / 日志重复 / `_KNOWN_CODES` 混淆 / 裸数字误判 | **多数可合并后处理**；「非 JSON 分支无测试」建议合并前补（10 行，顺带覆盖 M-6）；`timeout=5.0` 的最坏耗时说明建议写进 docstring |
| T3 | `raise error from exc` 泄露异常链 | **合并前必修**（见 I-6，一个词） |
| T4 | `_num` 对 v/a 不可解析仍抛并中断生成器；`_price` 接受 inf；分钟级未知 autype 静默走 `n` | **可合并后处理**，但 `_num` 建议紧随（见 M-2）；「分钟级未知 autype 静默 `n`」与 `_dividend_for` 的显式抛错不对称，建议同批处理 |
| T5 | `_period_of` 移出 fail-open 分支；`_last_trading_day` 逐次 warning | **可合并后处理**（防御性退化，无实际影响） |
| T5 | 整周/整月休市仍 fail-open，time_key 落在非交易日 | **合并前应修**（见 I-4），它与「日历可用但周期无交易日」应当丢弃的语义冲突 |
| T6 | 模块 docstring `:24-25` 仍写旧停牌规则；告警文案把 `_create_item_dict` 返回 None 也计作「停牌/未走完」 | docstring **合并前顺手改**（M-1）；告警文案可合并后 |
| T7 | **双层重试叠加** | **合并前应定方案**（见 I-5），不建议继续 defer |
| T7 | `bsp_reader` docstring 仍写 BaoStock；`--full` 全空仍退出 0；日志格式重复 | **可合并后处理**（`--full` 全空退出 0 已由 I-2 的告警补强覆盖） |
| T8 | `main` 只 `do_init` 不 `do_close`；零分钟任务配置也会因缺证书 exit 1；能力判定两份真源（`IngestUtil.source_supports_index_intraday` vs 类属性） | **可合并后处理**。「零分钟任务也 exit 1」是失败关闭的合理后果；两份真源建议加交叉注释 |
| T9 | 2027 日历未实测；`MairuiAPI._get_calendar` 仍直连 `exchange_calendars`；下界 `< first_session` 返回 False 与 `exchange_calendars` 不一致 | **`_get_calendar` 合并前应修**（见 I-1）；2027 实测受证书/接口限制，可合并后；下界不一致已测试固化且实际不可达 |
| T10 | 2009 前股改点因子差异；北交所无源；**HFQ 未验证**；麦蕊复权仅 2 位小数 | **HFQ 合并前应定**（见 I-3）；其余记入风险（见下） |
| T12 | 主树 DuckDB 分钟线仍 QFQ；生产 PG 未迁移；`chan_stable_prefix` 14 条分钟缓存键不含 autype；`chan_snapshot` 指纹不覆盖 autype | **前两项是合并前置**（见 C-1，含守卫与受跟踪 runbook）；后两项可合并后（重灌分钟线时清理；换口径仍须删除重算——建议写进 runbook） |
| T11 | 证书前缀剥离、`minute.json` 5,220 只改 NONE、example 拆混排 | **已修完** ✅（`licence_util.normalize_licence` 有 3 种输入单测；配置实测 `(K_5M..K_60M, NONE)` 各 5,220） |

## 已知风险核实

1. **2009 年前股改点因子库差异（`fr` vs BaoStock，600000 2006-05-12 单日差 22%+）** — **部分到位**。已记入台账「已知限制」，无代码级告警或补偿。后果是该窗口的结构/BSP 会随源变化，已持久化的 PG 结构需重算（台账 out-of-scope 也记了）。建议：重灌后对「2009 年前有数据的 40 只旧池」跑一次结构对比并把差异写进报告，别只留在台账；可选在 `validate()` 之外加一条「跨源差异」抽检脚本。
2. **`exchange_calendars` 只到 2026-12-31；麦蕊日历只给当年+上年** — **不够**。PG 日历实测只有 2025-01-02 ~ 2026-12-31（485 行），2005-2024 与 2027 缺失；日线/推送侧已 fail-open（越界返回 `None`/按工作日兜底，不会停摆），但**周/月归一与未走完过滤会在 2027-01 起静默降级**，且今天距该边界约 3 周。修法见 I-1（改用 PG 日历，接口公布 2027 后自动延伸）。
3. **双层重试叠加（内层 3 + 外层 3）** — **未处理**。最坏 16 请求/分块、退避约 175s + 超时约 80s；配合 `ABORT_AFTER=10`，单次故障可空转 40 分钟以上并持续加压限频接口。修法见 I-5。
4. **`MairuiAPI._get_calendar` 仍直连 `exchange_calendars`，未用 T9 的 PG 日历** — **确认未处理**（`MairuiAPI.py:163-179`）。这是风险 2 的根因，也是双日历不一致的来源。见 I-1。
5. **主树 DuckDB 分钟线仍 QFQ（334,020 行）、生产 PG 未迁移** — **部分到位**。`Script/migrate_minute_autype.py` 质量不错（dry-run、`--yes-i-have-backup`、事务、前后计数、幂等），台账也写了 5 步顺序；但顺序说明在未跟踪的 `.superpowers/` 下，且 `catch_up` 没有守卫，迁移前误触「批量同步」会把分钟 QFQ 结论写回 PG。见 C-1。
6. **麦蕊复权值只有 2 位小数（低价段 1%~7% 量化误差）** — **仅记录，无缓解**。对 1~2 元低价股，0.01 的量化在等比复权下相当于 1%~7% 的相对误差，足以影响包含关系与笔的判定。建议：至少对 `close < 2` 的标的在灌数时打一条 warning（或在验收报告里列出低价股清单），让「结构差异」有可追溯来源。
7. **北交所无数据源** — **可接受**。`_MARKETS` 接受 `BJ`（`to_mairui_code`），但 `/hslt/list` 实测不返回 BJ、股池配额为 0，因此不会自动产生 BJ 任务。若人工指定 BJ 代码，会在麦蕊侧失败并进入重试链（叠加 I-5）。建议在 `CMairui` 入口对 `BJ` 明确抛错（"当前数据源无北交所数据"），把「反复重试」变成一次清晰失败。

## Recommendations

按优先级：

1. **C-1**：给分钟级非 `NONE` 键加守卫 + 把合并 runbook 与 T12 SQL 落到受跟踪位置。这是唯一会静默撤销已完成数据迁移的路径。
2. **I-1 + I-4**：`MairuiAPI` 改用 PG 日历（单一真源，随接口延伸），并把「日历可用但周期内无交易日」从 fail-open 改成丢弃。2027 边界约 3 周后到期，这两条一起做才闭环。
3. **I-3**：HFQ 要么实测后改 `br`，要么显式拒绝；不要留一个静默错配的可达路径。
4. **I-5 + I-6**：重试层数收敛到一层（建议外层保留、内层 0/1），并把永久错误分支的异常链断掉。两者都是几行改动，收益是限频压力与证书安全。
5. **I-2**：`--full` 全量模式补空分块告警与汇总；补一条「首块成功后后续分块为空」的测试。
6. **M-1**：改掉与实现矛盾的模块 docstring（两行）。
7. 合并前把 `update-mac.sql`、计划文档的 `f`→`fr` 注记、`detect_gaps` docstring 一并顺手更新（纯文档，零风险）。
8. 合并说明里显式写「主树 DuckDB 分钟线迁移必须在启动服务/点批量同步之前完成」，并建议迁移窗口内临时关闭 EOD 链路（`EOD_CHAIN_ENABLED=0`）。

## Assessment

**Ready to merge?** With fixes

**Reasoning:** 换源本身（口径隔离、时间语义、失败开放、测试密度、实跑 904 passed）是扎实的，T10 的两个 Critical 与 T9 的日历越界回归都修得干净；但合并仍带一个会静默撤销 T12 数据迁移的路径（`catch_up` 无守卫 + runbook 未跟踪），以及周/月日历双真源（2027 边界约 3 周后到期）、HFQ 未验证口径、`--full` 静默空洞、重试放大与证书异常链这几处应在合并前收口——全部是低成本改动，不涉及架构返工。
