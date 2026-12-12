# SDD ledger — plan: 调研与需求分析/plans/2026-12-12-phase1-数据接入底座.md

工作区：`E:/CodingWork/01csh/chan.py/.worktrees/phase1-mairui`（分支 `phase1-mairui`）
基线：`bdbebf0`（752 passed / 186 skipped）
Spec：`调研与需求分析/02-数据接入与落库边界.md`、`_raw/实测记录-正式证书.md` §11

## Pre-flight 扫描（2026-12-12）

### 共享文件 / 接口的任务对

| 任务对 | 一方产出 | 另一方消费 | 发现 |
|---|---|---|---|
| **T2 ↔ T7/T9** | T2 新增 `autype_for()`，brief 说可放 `CEnum.py` **或** `IngestUtil.py` | T7 改 `IngestUtil.iter_ingest_jobs:274-292`；T9 改 `IngestUtil.get_calendar:126-133` | 🔴 若放 IngestUtil 会与 T7/T9 同文件冲突 |
| **T4 ↔ T5 ↔ T6** | 三者都改 `ChanAnalyse/DataAPI/MairuiAPI.py` | 同文件 | 🔴 必须串行 4→5→6 |
| **T7 ↔ T9** | T7 改 `IngestUtil.iter_ingest_jobs` | T9 改 `IngestUtil.get_calendar` | 🟡 同文件不同函数，并行有风险 → 串行 |
| T2 → T4/T5 | `autype_for(kl_type)` | `CMairui` 用它决定分钟级 dividend | ✅ 顺序满足 |
| T3 → T4 | `MairuiClient` / `MairuiError` | `MairuiAPI.py` 调用 | ✅ T3 先于 T4 |
| T4 → T7/T8 | `CMairui` | `download_kl` / `intraday_poll` 使用 | ✅ T4 先于 T7/T8 |
| T1 ↔ 其他 | `KLineStore` 加 `source` 列 | T7 写库时填 `source` | ✅ 不同文件；T1 先于 T7 |
| T7 → T10 | `source` 参数化 | `ingest_config` 加 `source` 字段 | ✅ 顺序满足 |
| T9 → T10 | 麦蕊股票列表 | 股池扩到 200 的来源 | ✅ 顺序满足 |
| T11 | 全部前序 | 端到端对照 | ✅ 最后 |

### 各任务自身一致性

| 任务 | 检查项 | 结果 |
|---|---|---|
| T1 | 测试用 `tmp_db_path`（`tests/DataAPI/conftest.py` 已有） | ✅ |
| T2 | 3 处硬编码位置（`chan_service.py:163`、`incremental_engine.py:75`、`bsp_store.py:724`）与 briefing 一致 | ✅ |
| T3 | 纯新建文件，无依赖 | ✅ |
| T4 | 构造签名必须 5 个关键字参数；`SetBasciInfo` 不联网 | ✅ |
| T5 | 仅改 `MairuiAPI.py` 内部 | ✅ |
| T6 | 仅改 `MairuiAPI.py` 内部 | ✅ |
| T7 | 6 处 BaoStock 硬编码 + `IngestUtil.iter_ingest_jobs` | ✅ |
| T8 | `poll_once` 已依赖注入，只改 `main` | ✅ |
| T9 | 4 个文件的元数据入口 | ✅ |
| T10 | 纯配置 + 跑灌数 | ✅ |
| T11 | 集成测试默认 skip | ✅ |

### Global Constraints 核对

| 约束 | 核对 |
|---|---|
| 不修改 `CChan`/`CBiList`/`CSegListChan`/`CZSList`/`CBSPointList` | ✅ 11 个任务均不触碰 |
| 证书只从环境变量读取，绝不写入代码/日志/测试/受跟踪文件 | ✅ T3 明确要求 |
| 域名 `api.mairui.club`；Pro 用 `pro.mairui.club` | ✅ T3 |
| 不高并发（503 规则） | ✅ T3 的 `min_interval` |
| 60 秒内最多 2 个来源 IP | ✅ 部署约束，代码不涉及 |
| `kline` 主键不得改动；新增列走惰性 DDL | ✅ T1 |
| 测试不触网（集成用例默认 skip） | ✅ T11 |
| 失败开放 | ✅ 各任务 |

### Rulings

- **Ruling: `autype_for()` 放 `ChanAnalyse/Common/CEnum.py`** — 因为 T7/T9 都要改 `IngestUtil.py`，放那里会造成同文件冲突；`CEnum.py` 是 AUTYPE/KL_TYPE 枚举的归属地，语义上也更合适 — 若错：`CEnum` 多一个函数依赖 KL_TYPE（同文件内已有），无循环导入风险。
- **Ruling: T4→T5→T6 串行** — 三者都改 `MairuiAPI.py`，并行会冲突 — 若错：返工。
- **Ruling: T7 先于 T9（同为 IngestUtil.py）** — 避免同文件并行 — 若错：返工。
- **Ruling: 并行批次为 T1+T2+T3 → T4 → T5 → T6 → (T7+T8) → T9 → T10 → T11** — 兼顾文件冲突与依赖 — 若错：某批次需重排。

## 任务进度

（待填）

### Task 1 — 完成实现，review 待派
- 提交 `d91c8ad`（BASE `bdbebf0`），`tests/DataAPI/` 16 passed（7/7 in test_kline_store）
- 实现：`_COLUMNS`/`_TABLE_SCHEMA` 加 `source`，新增 `_LAZY_DDL` 幂等补列，主键未动，upsert 缺失即 NULL
- ⚠️ Concern（中间状态风险）：`read_only=True` 不执行 ALTER，未迁移的旧 schema 库若直接走 `CDuckDB` 只读查询会因缺列失败；需一次写打开（灌数/回填）完成迁移
- Ruling: 接受该中间状态 — Phase 1 T10 全量回填必然写打开会触发迁移；合并后在主树先跑一次写打开再启动服务 — 若错：旧库在 T10 之前被只读查询会 500

### Task 1 — fix round 1/5 启动
- review ❌ Needs fixes（1 Important，近 Critical）
- **Important-1**：`read_only=True` 不执行 `_LAZY_DDL`，而 `query()` 的 SELECT 写死含 `source` → 20+ 处只读消费方读未迁移旧库会 Binder Error
- 修法：`query()` 先 `PRAGMA table_info('kline')`，缺 `source` 时 `NULL AS source` 兜底（不改只读为写打开，避免抢锁）+ 补「旧 schema + read_only」用例
- 另修 2 Minor：显式列名 INSERT；补双写幂等用例
- 修正 Ruling：之前「T10 回填会触发迁移」不足 — 中间状态会让只读路径 500，必须现在修

### Task 3 — 完成实现，review 已派发
- 提交 `4c80f01`（BASE `d91c8ad`），8 passed，全 monkeypatch 不触网
- Concerns：107 归不可重试（实测语义）；网络异常可重试（最坏 35s）；实例内加锁串行化；无 close()
- reviewer `agent_25c9a148`

### Task 2 — DONE_WITH_CONCERNS，按 handling-reports 处理
- 提交 `3fe2b2b`，新测试 3 passed；全量 766 passed
- 实现：`CEnum.autype_for`；3 处指定硬编码 + **3 处同文件传播点**（chan_service:191、bsp_store.get_price_at、子级别 L1）；新增迁移脚本（dry-run，未执行）
- **Concern 4（范围缺口，先修）**：范围外还有 4 处分钟级 `AUTYPE.QFQ` 硬编码 → `strategy_engines/vol_breakout.py:76`、`bsp_reader.py:119/184`、`wecom/pushers/market_close.py:68`；不修则迁移后分钟策略/推送读不到数据
- **Concern 2（计划缺陷，新增任务）**：PG 存量未处理 — `bsp_index/chan_structure/chan_snapshot/recompute_cursor` 的分钟级 QFQ 行未迁移，而列表查询不按 autype 过滤 → 迁移后出现 QFQ+NONE 重复分钟买卖点；snapshot 不能只 relabel
- **Ruling: 新增 T12「PG 分钟级结论迁移/重算」，排在 T10 之后、T11 之前** — 只迁 DuckDB 不迁 PG 会让买卖点列表重复 — 若错：多一轮重算
- **Ruling: T2 补修 Concern 4 的 4 处硬编码（扩大本任务范围）** — 它们与 T2 改的 3 处是同一类缺陷，分离成新任务只会再开一次 context — 若错：多改 4 行
- Concern 3（3 处传播点）交 review 确认；Concern 5（BaoStock adjustflag=3）归 T7/T9

### Task 1 — fix round 1 完成，re-review 已派发
- fix 提交 `fcdec09`（父 `3fe2b2b`），`tests/DataAPI/` 26 passed，全量 768 passed / 186 skipped
- Important-1：`query()` 先 `PRAGMA table_info`，缺列时 `CAST(NULL AS VARCHAR) AS source` 兜底，未改只读语义
- Minor-1：upsert 改显式列名；Minor-2：补只读旧库 + 双写幂等用例
- Concerns：NULL 兜底只覆盖 source（未来加列需同法）；每 query 多一次 PRAGMA 往返
- re-reviewer `agent_b7b3d72c`

### Task 3 — review ❌ Needs fixes，fix round 1 启动
- **Important-1**：`_parse_response` 的「JSON error 字典」判定早于 HTTP 状态判定（`mairui_client.py:221-226`）→ `{"error":"Service Unavailable"}` 形态的 429/503 被判不可重试，违反约束
- **Minor-1（一并修）**：网络异常最坏耗时 95s 非 35s（15s×4 + 5+10+20）；`MissingSchema`/`InvalidURL` 等永久错误也被重试
- **Minor-5（安全，一并修）**：urllib3/requests 的 DEBUG 日志会打出含 licence 的完整 URL，而 `test_never_logs_licence` 因 session 被替换看不到；需在模块内把 urllib3 logger 固定到 INFO
- Minor deferred：非 JSON 分支无测试、FakeSession 丢弃 url/params、107 无测试、Session 无 close、日志重复、_KNOWN_CODES 混淆、裸数字误判

### Task 1 — fix round 1 完成，结项
- `Task 1: fix round 1/5 (3 addressed, 0 open — 只读缺列兜底 + 显式列名 + 双写幂等; commit fcdec09)`
- re-review 实跑 `test_kline_store.py` 9 passed，确认旧库只读路径返回可读 DataFrame 且 `source=None`（非 NaN）
- 无新增 Critical/Important
- **Task 1: complete (commits d91c8ad + fcdec09, review clean after fix round 1)**
- 遗留非阻塞：模块 docstring 未提只读兜底；`_select_columns` 只特判 source；每条 query 多一次 PRAGMA

### Task 3 — fix round 1 完成，re-review 已派发
- fix 提交 `3d9d6cb`（父 `fcdec09`），11 passed（+3 新用例：429 JSON body / MissingSchema / urllib3 level）
- Important-1：429/503 判定置于 error 字典兜底之前
- Minor-1：超时 15s→5s；配置类 URL 错误立即失败（最坏从 95s 降到 55s）
- Minor-5：urllib3 三个 logger 固定 INFO
- re-reviewer `agent_0176b577`

### Task 2 — fix round 1 完成，完整 review 待派（首次 review）
- fix 提交 `8c06c14`，4 处硬编码全部改经 `autype_for`
- **额外发现（既有 bug）**：`bsp_reader` 的 `from .incremental_engine import ...` 解析到不存在子模块 → 补算链路一直失败；改为 `..incremental_engine` 后 `:184` 的修复从死代码变活，**属行为变化**，需 review 确认
- 测试：新增 4 例含 mutation 验证；`tests/` 775 passed / 186 skipped
- Concerns：`vol_breakout:249/287` 与 `scheduler.py:37` 的 `autype="QFQ"` 默认值未改（引擎契约为日线，默认正确）；导入修复未端到端验证；PG 存量归 T12；3 条既有 ruff 告警未顺手改

### Task 3 — fix round 1 完成，结项
- `Task 3: fix round 1/5 (3 addressed, 0 open — 429/503 判定顺序 + 超时/永久错误 + urllib3 日志; commit 3d9d6cb)`
- re-review 确认：429/503 优先于 error 字典兜底、`_PERMANENT_REQUEST_ERRORS` 分类正确、三个 urllib3 logger 固定 INFO
- 无新增 Critical/Important
- **Task 3: complete (commits 4c80f01 + 3d9d6cb, review clean after fix round 1)**
- 精度残留（非阻塞）：`timeout=5.0` 是 connect/read 各 5s，真实最坏约 75s+；读超时降低会让慢接口更易重试

### Task 2 — 完整 review ❌ Needs fixes，fix round 2 启动
- **Important-1**：分钟级「手动重算」入口仍写死 QFQ — `routers/chan_config.py:61-66`（`RecomputeRequest.autype` 默认 `"QFQ"`）+ `Front/src/api/modules/chanConfig.ts:26`（默认 `'QFQ'` 并总是上送）→ 迁移后 `recompute_stock(code,"30m","QFQ")` 返回 None，前端仍弹「数据库索引已刷新」
- 修法：`autype` 改 `Optional[str]=None`，服务端按 `autype_for(KL_TYPE[period])` 解析；前端取消 `'QFQ'` 默认值
- **Minor-1 转派 T7**：`Data/download_kl.py:502` 的 `--autype` 默认 `QFQ`，手工灌分钟线可再写 QFQ 行 → 并入 T7 dispatch
- 一并修 Minor-6：`fetch_current_prices` 缺「一页混 D + 30m、按 autype 分组」的核心用例
- 其余 Minor deferred（脚本 CTE 冲突指引、commit 后错误文案、秒级边界、日线默认 QFQ TODO、类型注解）
- reviewer 确认：3 处传播点必需且无语义漂移；`bsp_reader` 导入修复安全（`strategy_engines/` 下确无 `incremental_engine.py`，惰性导入无环，失败仍兜住）

### Task 2 — fix round 2 完成，re-review 已派发
- fix 提交 `45a02b7`（父 `8c06c14`），`tests/` 777 passed / 186 skipped
- Important-1：`RecomputeRequest.autype` → Optional；`_resolve_autype(period, autype)` 显式优先、缺省 `autype_for(PERIOD_MAP[period])`；前端不再上送；响应回显生效口径；mutation 验证
- Minor-6：混合用例断言 2 次查询 + 分组 `{"QFQ":[K_DAY],"NONE":[K_30M]}`
- 注意：前端实际目录实名小写 `front/`（CLAUDE.md 写 `Front/`）
- re-reviewer `agent_e27d4d90`

### Task 2 — fix round 2 完成，结项
- `Task 2: fix round 2/5 (2 addressed, 0 open — 重算入口 autype + 混合级别用例; commit 45a02b7)`
- re-review 实跑 2 个新用例，确认 30m/5m→NONE、1d/D→QFQ、响应回显、显式 qfq 归一
- 无新增 Critical/Important
- **Task 2: complete (commits 3fe2b2b + 8c06c14 + 45a02b7, review clean after fix round 2)**
- 转派 T7：`download_kl.py:502` 的 `--autype` 默认 QFQ
- 既有观察（非本轮）：前端目录在 git 索引里是小写 `front/`（Windows 大小写不敏感）；`ChanConfigDrawer` 在 200 accepted 时无条件弹「已刷新」

### 并行批 1 全部结项（T1/T2/T3）

### Task 4 — 完成实现，review 已派发
- 提交 `f65a98d`（BASE `45a02b7`），`test_mairui_api.py` 12 passed，`tests/DataAPI` 41 passed
- 实现：代码/周期/除权映射、升序 yield、OHLC 修正、不联网的 SetBasciInfo、证书生命周期
- Concerns：`is_stock` 前缀启发式；未做真实端到端；**`pc/sf` 不保留，T6 停牌过滤需调整映射点**
- reviewer `agent_afa9e579`，已说明范围边界（time_key 归 T5、周月/停牌归 T6）

### Task 4 — review ❌ Needs fixes，fix round 1 启动
- **Important-1**：缺失/空价格被 `_num` 静默变 0.0，再被 `_repair_ohlc` 洗成「合法价」→ 伪造 K 线绕过 0 价防线（`MairuiAPI.py:88-92` + `:167-170` + `:140-155`）
- **Important-2**：`CTime.auto` 由字符串形状决定而非级别（`:95-119`）→ 若日线返回 `"2026-12-11 00:00:00"`，日线 ts 落在 00:00，破坏 `Chan.py:623` 的父子包含
- 一并修：Minor-1 `_dividend_for` 直接用级别判断；Minor-3 缺 `t` 的 KeyError 加上下文；Minor-7 补边界测试（非正价格、日线带 00:00:00、缺 t）
- reviewer 确认：`pc/sf` 不保留是合理的（CKLine_Unit 无对应字段，T6 可直接读原始 row）；`is_stock` 前缀启发式不影响缠论；类级共享客户端设计正确

### Task 4 — fix round 1 完成，re-review 已派发
- fix 提交 `dd88c7a`（父 `f65a98d`），目标文件 17 passed，全量 794 passed / 186 skipped
- Important-1：缺/空/非正价格 → 跳过 + 带 code/time/原始行 warning；仅四价为正才 repair
- Important-2：`auto` 按级别判定（`k_type.value >= K_DAY`）
- Minor-1：`_dividend_for` 直接判级别、未知 autype 抛错；Minor-3：缺 `t` 带上下文；Minor-7：补 5 个边界测试（先红后绿）
- re-reviewer `agent_d9b57415`

### Task 4 — fix round 1 完成，结项
- `Task 4: fix round 1/5 (5 addressed, 0 open — 伪造价/CTime.auto/除权判定/缺t/边界测试; commit dd88c7a)`
- re-review 确认：`_price` 返回 None 而非 0.0；`_create_item_dict` 行级跳过 + warning；`auto` 与字符串形状解耦；17 tests
- 无新增 Critical/Important
- **Task 4: complete (commits f65a98d + dd88c7a, review clean after fix round 1)**
- out-of-scope 记录：`_num` 对 v/a 不可解析仍抛并中断生成器；`_price` 接受 inf；分钟级未知 autype 静默走 n

### Task 5 — review ❌ Needs fixes，fix round 1 启动
- **Important-1**：XSHG 日历覆盖到 **2026-12-31**（实测 exchange_calendars 4.13.2，sessions 2006-12-12…2026-12-31）→ 2027-01 起周/月归一静默降级（保留周日 key），且 `_warned_fail_open` 永久去重 → 首次告警后无信号；2006-12-12 前的历史同理会与 BaoStock 产生同一周的两种 time_key
- 修法：用 `cal.last_session` 区分「日历未加载」与「超出覆盖」，告警带覆盖截止日；补覆盖边界测试；确认升级策略
- 一并修：Minor-1 补类型注解；Minor-2 缓存 `period → last_session`（周线回补 O(bars×sessions)）；Minor-4 与 `IngestUtil` 的重复逻辑加交叉引用注释；Minor-6 补告警去重与跨年周用例
- reviewer 确认：周线周日→周五、月线→月末最后交易日已用真实 XSHG 核对；日/分钟语义未被改回；失败开放不抛

### Task 5 — fix round 1 完成，re-review 已派发
- fix 提交 `02a78f0`（父 `d9c471e`），目标 11 passed，全量 805 passed / 186 skipped
- Important-1：区分「日历未加载 / 超出覆盖之后 / 之前 / 周期内无交易日」；超覆盖告警带 `2026-12-31`；跨截止日那周仍正确映射；覆盖边界 mock 测试
- Minor：`t_raw: str` 注解、`_period_last_cache` O(1)/bar、与 IngestUtil 语义差异交叉注释、告警去重 + 跨年周用例
- 🔴 **运维结论（转 T10）**：`exchange_calendars 4.13.4`（最新）仍只覆盖 1999–2026，升级无用 → 需等上游含 2027 的版本，并在 T10/运维加 `cal.last_session >= today + 45d` 检查
- re-reviewer 待派

### Task 5 — fix round 1 完成，结项
- `Task 5: fix round 1/5 (5 addressed, 0 open — 日历覆盖边界/缓存/注解/交叉注释/用例; commit 02a78f0)`
- re-review 实测确认：4.13.2 first=2006-12-12 last=2026-12-31；跨截止日周仍正确映射；告警带截止日；`_period_last_cache` O(1)/bar
- 无新增 Critical/Important；2 个 Low：`_period_of` 移出 fail-open 分支（防御性退化）、`_last_trading_day` 逐次 warning（沿用旧模式）
- **Task 5: complete (commits d9c471e + 02a78f0, review clean after fix round 1)**
- 残余风险（转 T10/运维）：整周/整月休市时仍失败开放，time_key 会是非交易日；需 `cal.last_session >= today+45d` 检查

### Task 6 — 完成实现，review 已派发
- 提交 `e534141`（BASE `02a78f0`），9 passed，全量 814 passed / 186 skipped
- 实现：`_completed_session`（15:00 边界）、`_is_unfinished_period_bar`、`_is_suspended_row`（sf=1 或 v/a 双 0）、`keep_suspended=False`
- Concerns 待 review：周五 15:00 后本周才算走完；双 0 要求 v/a 都存在；**分钟级无成交 bar 也会被当停牌丢弃**；`keep_suspended` 无法经 CChan 传入
- reviewer `agent_d8ef01ca`

### Task 7 / Task 8 — 并行派发
- T7 implementer `agent_9d5363d0`：`download_kl.py` + `IngestUtil.py`（source 参数化，含转派的 `--autype` 默认值）
- T8 implementer `agent_9fb8ea8d`：`intraday_poll.py`（当日增量）
- 文件不冲突；T6 review 只读

### Task 6 — review ❌ Needs fixes，fix round 1 启动
- **Important-1**：「双 0」无条件用于分钟级（`MairuiAPI.py:347-368` + `:518`）→ 把真实无成交 bar 当停牌丢弃（北交所/ST/地量股 5 分钟级确有 v=a=0 真实 bar），造成 time_key 缺口、与 BaoStock 分钟路径分叉、IngestUtil 缺口校验误报
- **Ruling：修改 brief 规则 — 「双 0」只对 `k_type.value >= K_DAY` 生效；分钟级只认 `sf=1`** — 理由：分钟级无成交 ≠ 停牌（OHLC=最近成交价），日线级整日 v=a=0 才是停牌 — 若错：分钟级可能漏掉真停牌，但 `sf=1` 能兜住
- 一并修：Minor-1 `_completed_session` docstring 写明「有意不叠加 30 分钟 lag」；Minor-2 `_last_trading_day` docstring 已过时（仍写「麦蕊只返回已走完的周/月」）；Minor-4 整段被过滤时 warn-once；Minor-5 补跨年周/长假周/分钟 v=0 保留用例
- reviewer 确认：周六 yield 判断正确（与 `IngestUtil` 一致）、过滤位置选得对（原始 row）、失败开放一致

### Task 8 — review ❌ Needs fixes，fix round 1 启动
- **Important-1**：默认源改写后，缺 `MAIRUI_LICENCE` 的 `RuntimeError` 发生在 `get_kl_data()` 生成器内、被 `poll_once` 的 `list()` 触发 → 被 `run_once` 的通用 `except` 计入退避 → 「每只股票每轮 ERROR、无限重试、零落库」，`--once` 返回 0（配置错误被静默降级）
- 修法：`main` 在 `resolve_minute_source` 后对 mairui 源做启动校验（`CMairui.do_init()`），捕获 `RuntimeError` → `return 1`；`CMairuiToday` 补 `do_init`/`do_close`
- 一并修：Minor-1 写放大报告论证不成立（要么按 `begin_date` 内存过滤、要么 docstring 写明「保留当日修订自愈」）；Minor-2 `CMairuiToday` docstring 声明「不负责跨日回补」；Minor-4 补 MairuiError/非数组/非法级别的测试
- reviewer 确认：`[]` 语义贯穿链路（断言 backoff 空+游标不前进+库空）、`filter_closed_bars` 逐字节未动、akshare 路径原样、范围纪律好

### Task 6 — fix round 1 完成，re-review 已派发
- fix 提交 `eb5525a`（父 `7379c0e`），12 passed，全量 831 passed / 186 skipped
- Ruling 落地：`_is_suspended_row(row, k_type=None)`，双 0 仅日线及以上，分钟级只认 `sf==1`
- 新增 3 用例（跨年周、长假零交易日 fail open、5 分钟 v=0 保留）
- 一并修：lag docstring、`_last_trading_day` docstring、过滤比例异常 warn-once
- Concern 待 review 判断：默认 `k_type=None` 按分钟处理，日线调用漏传会让停牌过滤静默失效
- re-reviewer `agent_c8fb26c9`

### Task 7 — 完成实现，review 已派发
- 提交 `5fef30e`（BASE `eb5525a`），`tests/DataAPI` 85 passed，新文件 12 passed（先红后绿）
- 实现：CLI `--source` 缺省 mairui、fetch/relogin 按源分派、NON_RETRYABLE 按源、指数分钟剔除按源、`--autype` 按级别
- Concerns 待 review：库函数缺省源仍 baostock（兼容 WebAPI/Debug）；麦蕊失败开放 → 区间重刷不删本地行；T8 的 `iter_ingest_jobs(cfg)` 未传 source 时仍按 baostock 剔指数分钟
- reviewer `agent_b8f610d3`

### Task 6 — fix round 1 完成，结项
- `Task 6: fix round 1/5 (5 addressed, 0 open + Ruling 落地; commit eb5525a)`
- re-review 确认：`sf` 全级别先判、「双 0」仅 `k_type.value >= K_DAY`、T6 调用点已传 `self.k_type`、分钟 v=0 保留用例真实
- 默认 `k_type=None` → 分钟语义的判断：现仅两处调用，T6 显式传、T8 在调用前已对日线抛错，当下无风险；方向是「保留 bar」失败开放，漏传不丢数据
- **Task 6: complete (commits e534141 + eb5525a, review clean after fix round 1)**
- deferred minor：模块 docstring `:24-25` 仍写旧规则（`sf=1 或 v=0 且 a=0`），缺「日线及以上」限定；告警文案把 `_create_item_dict` 返回 None 也计作「停牌/未走完」

### Task 8 — fix round 1 完成，re-review 已派发
- fix 提交 `7327dbe`（父 `5fef30e`），9 passed，全量 838 passed / 186 skipped
- Important-1：`CMairuiToday` 补 do_init/do_close；`main` 启动期校验证书，缺 `MAIRUI_LICENCE` → 清晰错误 + return 1
- Minor-1：选「按水位预过滤」（内存丢弃 `time_key <= begin_date`），放弃同日修订自愈（docstring 已写）
- Minor-2 docstring；Minor-4 补 4 个测试
- re-reviewer `agent_41dfd76d`，重点核对 `<=` 边界与 docstring 是否真的声明了取舍

### Task 8 — fix round 1 完成，结项
- `Task 8: fix round 1/5 (4 addressed, 0 open — 启动校验/预过滤/docstring/测试; commit 7327dbe)`
- re-review 确认：启动校验在开游标前、akshare 的 do_init 是 no-op 不会 AttributeError、过滤边界 `> begin` 正确（当前 bar 已存）
- 无新增 Critical/Important
- **Task 8: complete (commits 7379c0e + 7327dbe, review clean after fix round 1)**
- out-of-scope：main 只 do_init 不 do_close（CLI 进程可接受）；无条件启动校验让「零分钟任务」配置也会因缺证书 exit 1（行为变化，符合失败关闭）

### Task 7 — review ❌ Needs fixes，fix round 1 启动
- **Important-1**：`--full` + mairui 「先清库、后失败开放」→ `download_kl.py:356-359` 预删全表、`do_init` 在其后；麦蕊空结果仍 `done: wrote 0 rows` + `return 0` → 一次故障抹掉全部历史
- **Important-2**：mairui 重试链路死代码 — `CMairui.get_kl_data` 吞 `MairuiError` 返回空（`MairuiAPI.py:513-518`）→ `fetch_with_retry` 永远看不到异常，退避/relogin/SESSION_RESET/ABORT 全不触发
- **Important-3**：双缺省致真实混源 — `bsp_reader.py:129` 直接 `ingest()` 未传 source → BaoStock；EOD 走 mairui；同 key 可能 baostock 历史 + mairui 尾部
- **Important-4**：T8 的 `iter_ingest_jobs(cfg)` 未传 source → 指数分钟静默剔除；且 T8 的 `--source {mairui,akshare}` 与 `SUPPORTED_SOURCES`（不含 akshare）冲突
- 裁决：Imp-1/2/3 + 给 `iter_ingest_jobs` 加 `include_index_intraday` 参数 → **T7 fix round 1**；T8 的调用方修复 → **T8 fix round 2**（重开）

### Task 7 — fix round 1 完成，re-review 已派发
- fix 提交 `80a94a2`（父 `7327dbe`），96 passed，全量 844 passed / 186 skipped
- I-1：mairui `--full` 首块成功后清空；全程空/失败保留旧行 + 告警
- I-2：`CMairui` 传输层 `MairuiError` 上抛（行级失败开放保留）；真实路径测试断言 3 次调用 + `[5,10]s`
- I-3：`bsp_reader._ensure_kl_data` 显式 `source="mairui"`
- I-4：`iter_ingest_jobs(..., include_index_intraday=None|True|False)`
- re-reviewer `agent_04160612`

### Task 8 — fix round 2 启动
- 用 T7 的 `include_index_intraday=True`（mairui 保留指数分钟）/ `False`（akshare 剔除）
- 避开 `SUPPORTED_SOURCES` 不含 akshare 的枚举冲突

### Task 8 — fix round 2 完成，re-review 已派发
- fix 提交 `0a8c714`（父 `80a94a2`），11 passed，全量 846 passed / 186 skipped，Debug 17 checks
- `CMairuiToday.supports_index_intraday = True`；`iter_intraday_jobs(cfg, minute_cls)` 据此传 `include_index_intraday`；`minute_cls=None` 沿用原判定
- 新增 2 测试（mairui 保留 / akshare 剔除指数分钟）
- re-reviewer `agent_bed1423d`

### Task 7 — fix round 1 完成，结项
- `Task 7: fix round 1/5 (4 addressed, 0 open — --full 防误删/重试生效/混源/显式参数; commit 80a94a2)`
- re-review 确认：清空发生在「首块 fetch+validate 成功后」虽仍先于 upsert（窗口收窄到单次写入）；传输层上抛 + 行级失败开放边界清晰；`bsp_reader` 显式 mairui 与 EOD 一致
- 无新增 Critical/Important
- **Task 7: complete (commits 5fef30e + 80a94a2, review clean after fix round 1)**
- ⚠️ deferred Minor（值得后续处理）：**双层重试叠加** — `MairuiClient` 内层 3 次重试 + `fetch_with_retry` 外层重试 → 最坏 4×4 请求、上百秒退避，限频压力大于修复前；建议去掉内层或外层只做重连
- 其他 out-of-scope：`bsp_reader` docstring 仍写 BaoStock；`--full` 全空仍退出 0（仅日志 warning）；日志格式重复

### Task 8 — fix round 2 完成，结项
- `Task 8: fix round 2/5 (1 addressed, 0 open — 指数分钟按分钟源保留/剔除; commit 0a8c714)`
- re-review 确认：能力判定用类属性（非类名猜测）、`minute_cls=None` 语义与改前逐字等价、`SUPPORTED_SOURCES` 未被触碰
- 无新增 Critical/Important
- **Task 8: complete (commits 7379c0e + 7327dbe + 0a8c714, review clean after fix round 2)**
- out-of-scope：能力判定有两份真源（`IngestUtil.source_supports_index_intraday` vs 新类属性），日后单改一处会漂移

### 并行/串行批次 1-2 全部结项（T1-T8）

### Task 9 — DONE_WITH_CONCERNS，review 已派发
- 提交 `92dd6a8`（BASE `0a8c714`），12 文件 +1730/−27，目标 32 passed，全量 878 passed / 186 skipped
- 实现：`/tcalendar/list` 落 PG（trade_calendar/trade_calendar_fetch，24h TTL，回退 exchange_calendars）；`gen_stock_list` 换 `/hslt/list`；`/hsstock/instrument` 写 up_price/dp_price/is_suspended/float_shares/total_shares/ipo_date；`stock.limit_flag` 首次赋值（is=1→2）；meta_sync 新增日频 instrument 域；DDL 同步
- Concerns 待 review：
  1. 2027 日历已请求但无证书未实测
  2. **`MairuiAPI._get_calendar` 仍直连 exchange_calendars，新建 PG 日历未被 T5 用上**（2027 边界仍在）
  3. `limit_flag=2` 表示停牌（instrument 无当日成交价）
  4. `--check-gaps` 范围受已落库年份限制
- reviewer `agent_b5e7996c`

### Task 9 — review ❌ Needs fixes（1 Critical + 12 Minor），fix round 1 启动
- 🔴 **Critical-1**：`MairuiCalendar.is_session` 对 `value > last_session` 返回 `False`（`trade_calendar.py:123-126`），而 `exchange_calendars` 越界抛异常被 except 兜住 → 旧 fail-open 变 fail-closed：
  - `IngestUtil._visible_session` → `date_to_session(previous)` → `expected_latest_time_key` 返回 2026-12-31 → 灌数判「已是最新」→ **2027 起日线灌数对所有已追平标的永久静默停摆**
  - `push_scheduler.is_trading_day` → 2027-01-04 返回 False → 推送被压制且不告警
  - 这是替换引入的回归，不是既有问题
- 修法：`is_session`/`date_to_session` 越界抛 `ValueError`（镜像 exchange_calendars）+ `push_scheduler` 越界 fail-open + 边界测试（`now=2027-01-04`、日历止于 2026-12-31）
- 一并修 Minor：1（`_desired_years` 只到今年±1，首轮回填到 2005）、6（`limit_flag=2` 与 `KLine_Unit` 的 0/-1/1 同名异值域，列注释写死或改名）、7（`get_calendar` docstring 夸大覆盖）、11（PG connect 无 timeout）
- reviewer 确认：失败回退真实、DDL 走 `_ensure_tables`、`/hslt/list` 转换正确、`limit_flag` 首次赋值、顺手修了「指数名被写成代码」的既有 bug

### Task 9 — fix round 1 完成，结项
- `Task 9: fix round 1/5 (1 Critical + 4 Minor addressed, 0 open; commit 0998bde)`
- re-review 确认：`is_session`/`date_to_session` 上界抛 ValueError、`expected_latest_time_key(2027-01-04) is None`、`push_scheduler` 越界 fail-open（非 cal is None 分支）、首轮回填 23 年只 1 次 GET/年、`limit_flag` 值域三处一致、`connect_timeout=5`
- 无新增 Critical/Important
- **Task 9: complete (commits 92dd6a8 + 0998bde, review clean after fix round 1)**
- 残余：2027 能否拉到待联网实测；`MairuiAPI._get_calendar` 仍直连 exchange_calendars（T5 周/月归一的 2027 缺口），建议单独切换；下界 `< first_session` 返回 False 与 exchange_calendars 不一致但有测试固化、实际不可达

### Task 10 — DONE_WITH_CONCERNS，review 待派
- 提交 `d702be9`，200 ok/0 failed，**6m43s**；复跑 200 skipped（幂等）
- 入库：200 code、1,293,097 行，全部 mairui/QFQ/K_DAY；time_key 0 违例、无停牌行、无 ≤0 价格
- 日历：PG 仅 2025-01-02 ~ 2026-12-31（485 行）；麦蕊只给当年+上年，2005-2024/2027/2028 永久错误
- **关键修复**：`klu_to_row` 原未写 `source` → 灌数落库一直 NULL；已修 + 回归测试
- Concerns：
  1. 🔴 **200 只全为深市**（列表深市在前，--limit 截断）→ 覆盖失真
  2. 129.3 万 vs 174 万：QFQ 对高分红老股返回非正价格被跳过（不伪造），历史有缺口
  3. 盘中分钟线 source 仍 NULL（超范围）
  4. 为读日历用了本地 dev PG（已回填 calendar 两表 + stock 表）

### Task 10 — review ❌ Needs fixes（2 Critical + 2 Important + 5 Minor），fix round 1 启动
- 🔴 **Critical-1**：股池「替换非扩容」— `gen_stock_list.py:241` `stocks[:limit]` 直接切麦蕊返回顺序（深市先）→ 200 只全 `sz.000xxx`，原 40 只 `sh.600xxx` 0 保留、不可复现
- 🔴 **Critical-2（复权口径错）**：入库「QFQ」是麦蕊 `f`（减法前复权），非项目等比语义；麦蕊另有 `fr`（等比前复权）
  - 证据：000002 1997 年 `f` 给出 -8.5（等比不可能为负）；000001 与 BaoStock 差 2010 年 35%、2024 年 2.3%（越早差越多 = 减法特征）
  - 「45 万行非正价格被跳过」与「2010 差 35%」同一根因；174 万→129 万缺口大概率可回收
- **Important-3**：行数 -26% 未达标；44/200 只截面起点不一致
- **Important-4**：扩池会静默改写既有 QFQ 行（PK 不含 source）
- 修法：`fr` 验证 → 改 `MairuiAPI.py:56` 映射 → 清空重灌；股池改「保留原 40 + 分层抽样」；分钟线 source 顺手补

### Task 10 — fix round 1 完成，结项
- `Task 10: fix round 1/5 (2 Critical + 2 Important + 2 Minor addressed, 0 open; commit df77c3e)`
- Critical-2 验证：`fr` 25 个采样点最大偏差 **0.2497%**；000001 从 `f` 的 5121 行/1997 起 → `fr` 的 **8496 行/1991-04-03 起**
- Critical-1 验证：配置 200 只不重复已排序，沪 90/深 110（沪主板 65、科创 25、深主板 60、创业 50），旧池 39/40（600053 ST）
- 73 万行解释成立：逐板块精确吻合（333,604/31,767/261,370/106,365），按上市年代拆分可解释；区间覆盖率中位 98.9%、最差 88.3%
- 无新增 Critical/Important
- **Task 10: complete (commits d702be9 + df77c3e, review clean after fix round 1)**
- 已知限制（记入风险）：2009 年前股改点因子库差异（600000 2006-05-12 单日 +22.2% vs BaoStock -5.99%）→ 该窗口结构随源变；北交所无源；HFQ 未验证；麦蕊复权仅 2 位小数（低价段 1%~7% 量化误差）
- out-of-scope：生产库重灌后 40 只旧池的 2009 前 QFQ 值变化 → 已持久化的结构/BSP 需重算；`02` 与 `plans` 里仍有「用 f」的过时指引

### Task 12 — DONE_WITH_CONCERNS，补做 pattern_signal
- 无代码改动（纯数据迁移）；四表删 3,303 条「分钟级+QFQ」（bsp_index 3243 / chan_structure 20 / chan_snapshot 20 / recompute_cursor 20）
- 备份：`E:/CodingWork/01csh/_task12_backup_20261212/`（778MB pg_dump + 4 个 .copybin + 审计 CSV + manifest）
- 事务内删除→回灌→核对通过；日线及以上 4,683 行逐行不变；分钟级 catch_up 扫描 0 键（worktree 无分钟线）→ 0 行，如实
- **Concern-1（补做）**：`pattern_signal` 仍有 2,540 条分钟级 QFQ，查询不按 autype 过滤
- **Concern-2（运维）**：主树 DuckDB 分钟线仍 QFQ（334,020 行）→ 主树跑 catch-up 前必须先跑 `Script/migrate_minute_autype.py`
- Concern-3：`chan_stable_prefix` 14 条分钟缓存键不含 autype → 重灌分钟线时清理
- Concern-4：生产 PG 未迁移，需按报告 SQL 先备份
- Concern-5：`chan_snapshot` 指纹不覆盖 autype → 未来换口径仍须删除重算

### Task 12 — fix round 1 完成，结项（纯数据迁移，无代码 diff）
- `Task 12: fix round 1 (pattern_signal 2540 行清理; 5m 338/15m 443/30m 1226/60m 533)`
- 备份：`pg_dump_pattern_signal_20261212.sql`（23,555 行）+ `minute_qfq_pattern_signal.copybin`（2,540 行，sha256 6f23eca5…）+ audit CSV + manifest
- pattern_signal 总行数 23,555 → 21,015；日线及以上 21,015 行逐行不变；分钟列表查询全 0
- 库内无 pattern 专属游标/水位表；形态行随 `recompute_stock` 再生
- **Task 12: complete（累计清理 5 表 5,843 条分钟级 QFQ：bsp_index 3243 / chan_structure 20 / chan_snapshot 20 / recompute_cursor 20 / pattern_signal 2540）**

### 合并后正式操作顺序（写入合并说明）
1. `Script/migrate_minute_autype.py`（主树 DuckDB 334,020 行分钟线 QFQ → NONE）
2. 灌分钟线（麦蕊，不复权，`autype='NONE'`）
3. catch-up 重算分钟级结论
4. 清理 `chan_stable_prefix` 的 14 条分钟缓存（SQL 在 task-12 报告）
5. 生产 PG 按 task-12 报告 SQL 先备份再执行同类清理

### Task 11 — DONE_WITH_CONCERNS，fix round 1 启动
- 提交 `de75d4f`，24 例（无证书 24 SKIPPED；带证书 15 passed / 9 skipped）
- 验收成果：time_key 序列 5/5 一致；2023 后收盘价最大差 **0.1204%**；sz.301027 停牌 3 日未入库；source 100% 非 NULL；日线 time_key 100% 合规；跨进程持锁读 20/20、最大 0.35s
- **Concern-1 根因已定位（controller 实测）**：`lisence.md` 格式为 `mairui：2A1F334E-...`（带中文冒号前缀），T11 读取时未剥离 → 服务端报「Licence证书不存在」；剥离后日线/周线/分钟全部正常
- **Concern-2**：`Data/ingest_config.minute.json` 5,220 只全部 `QFQ`、`defaults.autype='QFQ'` → 灌分钟线会写出 QFQ 行
- 周线实测 `t=2026-12-06`（周日）→ 印证 T5 归一必要性

### Task 11 — fix round 1 完成，结项
- `Task 11: fix round 1 (2 concerns addressed; commit 25d985c)`
- 有效证书下 `tests/integration/` **34 passed**；默认 8 passed / 26 skipped；全量 **904 passed / 212 skipped**；ruff 全绿
- Concern-1：`tests/integration/licence_util.py` 剥离 `mairui：`/`biyingapi:` 前缀（3 种输入单测）；在线复核日线差 0.1204%、周线 101 根全落最后交易日、分钟 240 根按 NONE 落库回读一致
- Concern-2：`minute.json` defaults + 5,220 只 autypes 批量改 NONE；example.json 拆混排；index/all_stocks 无分钟级
- **Task 11: complete (commits de75d4f + 25d985c, review clean after fix round 1)**

### Phase 1 全部 12 个任务完成（T1-T12）
- 分支范围 `bdbebf0..25d985c`
- 全量 904 passed / 212 skipped

### 整分支 review 完成（EB-MiniMax-M4）
- 报告：`final-review.md`；范围 `bdbebf0..25d985c`（24 提交 / 45 文件 / +13,488 −5,410）
- 独立复跑 904 passed / 212 skipped；约束逐条核对无违例
- **Critical 1 / Important 6 / Minor 17**
- **C-1**：`catch_up` 会把主树 DuckDB 的分钟级 QFQ 键交给 `recompute_stock` → 重新写出 T12 刚删的 5,843 条；且 runbook 在未跟踪的 `.superpowers/` 下
- **I-1**：`MairuiAPI._get_calendar` 仍直连 exchange_calendars（2027 边界 3 周后到期，双真源）
- **I-2**：`--full` 首块清空后，后续空/失败分块静默留下历史空洞
- **I-3**：HFQ 仍映射 `b`（价差减法），与 QFQ 修的是同类缺陷
- **I-4**：周期内零交易日时保留原始 bar → 幻影周/月 bar
- **I-5**：双层重试叠加（最坏 16 请求/分块、40 分钟空转）
- **I-6**：永久异常 `raise ... from exc` 泄露含证书的 URL
- 合并前必修（分诊）：C-1、I-1、I-3、I-4、I-5、I-6 + M-1

### 整分支 fix wave — 派发（一轮）

### 整分支 fix wave — 完成
- 3 commits：`525cc07`（C-1 守卫）/ `3d253dd`（I-1..I-6 + M-1/M-7）/ `9ab0ea5`（M-10/M-11）
- 923 passed / 212 skipped（+19 用例）
- I-3 实测：`br` 3/5 只原始价差 <0.03%、另 2 只归一化 <0.03%；`b` 归一化最大 16.9% → 已改 `br`
- **C-1 第二部分（runbook）由 controller 补做**：`调研与需求分析/phase1-合并运维手册.md`（受跟踪）
- re-reviewer `agent_8797a96a`

### 整分支 fix wave — re-review 完成，C-1 完整收口
- C-1 ① 守卫 ADDRESSED（覆盖 catch_up force=True/配置面板/单只重算/CLI 全部写回路径，不误伤日线）
- C-1 ② runbook：re-review 时 NOT ADDRESSED，**controller 随后以 `b984df1` 提交 `调研与需求分析/phase1-合并运维手册.md`** → 完整完成
- I-1..I-6、M-1/M-7/M-10/M-11 全部 ADDRESSED
- 无新增 Critical/Important
- 3 个 Low 裁决为 deferred：
  - `Ruling: _with_coverage_filler 在 try 外（仅 XSHG 变 tz-aware 才触发，已核实不成立）→ 合并后处理`
  - `Ruling: _coverage_bounds 返回 (None,None) 时 fail-closed（真实实现不可达）→ 合并后处理`
  - `Ruling: _client_retries 类级状态（各脚本独立进程）→ 合并后处理`
- **Phase 1 ready to merge**
