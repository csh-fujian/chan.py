# SDD ledger — plan: 调研与需求分析/plans/2026-12-12-phase0-安全网与零成本收益.md

工作区：`E:/CodingWork/01csh/chan.py/.worktrees/phase0-mairui`（分支 `phase0-mairui`）
基线：`e0c1839`（708 passed, 186 skipped）
Spec：`调研与需求分析/04-架构优化.md`、`调研与需求分析/07-分阶段实施路线图.md`

## Pre-flight 扫描（2026-12-12）

### 共享文件 / 接口的任务对

| 任务对 | 一方产出 | 另一方消费 | 发现 |
|---|---|---|---|
| T1 → T2 | `tests/DataAPI/` 包 + `tmp_db_path` 夹具 | T2 的测试文件放同包 | ✅ 一致（T2 Interfaces 已声明 Consumes） |
| T1 → T3 | 同上 | T3 的测试文件放同包 | ✅ 一致 |
| **T4 ↔ T5** | T4 改 `stock_store.py:1518-1575` 为窗口 SQL | T5 要求同一文件改用 `KLineStore` | 🔴 **冲突**：`KLineStore.query()` 是单 code 接口，不支持多 code + `QUALIFY` |
| T6 ↔ T9 | T6 改 `chan_structure.py:59`（K 线段加字段） | T9 重构 `chan_structure.py:19-23,46-113` | 🔴 **冲突**：T9 要求「与改造前逐字一致」，但 T6 已改过输出 |
| T6 → T8 | T6 产出 `build_structure_context`（含成交额） | T8 的 `get_multi_level_structure` 逐周期调它 | ✅ 一致（T9 保持签名不变） |
| T7 ↔ T8 | T7 改 `registry.py` + `runner.py:48-58` | T8 改同样两处 | ✅ 顺序追加，无冲突 |
| T7/T8 → T9 | T8 消费 `build_structure_context` | T9 重构该函数但**签名与返回类型不变** | ✅ 一致；T9 Step 6 跑全量回归兜底 |
| T5 内部 | 6 处裸连接（`chan_service`/`monitor_store`×4/`kl_reader`/`routers/stocks`/`stock_store`） | 同任务内改 | ✅ `stock_store` 与 T4 的冲突已在上行裁决 |

### 各任务自身一致性

| 任务 | 检查项 | 结果 |
|---|---|---|
| T1 | Step 1 测试引用 `tmp_db_path`，Step 3 才定义夹具 | ✅ 符合 TDD「先失败」顺序 |
| T2 | 断言可能与实现不符，Step 3 写明「以代码为准修正断言」 | ✅ 补测试场景允许 |
| T3 | `validate` 返回约定「以实际为准」 | ✅ 一致 |
| T4 | 产出签名不变（`portfolio/service.py:557,693` 依赖） | ✅ 一致；Step 5 有回归 |
| T5 | 6 处函数签名与返回值不变 | ✅ 一致；Step 5 全量回归 |
| T6 | 产出「结构不变，仅 K 线段多字段」 | ✅ 一致；`CTX_KLINES=20` 不变 |
| T7 | 产出 `query_signal_outcome(kind, bsp_type, horizon) -> str` | ✅ 一致；≤8000 字符约束在 Review Focus |
| T8 | 产出 `get_multi_level_structure(code, periods) -> str` | ✅ 一致 |
| T9 | 产出 `ContextSection` / `SECTIONS` / `build_structure_context` 签名不变 | ✅ 一致 |

### Global Constraints 核对

| 约束 | 核对 |
|---|---|
| 不修改 `CChan`/`CBiList`/`CSegListChan`/`CZSList`/`CBSPointList` | ✅ 9 个任务均不触碰 |
| 测试不触网、不连 PG | ✅ T7/T8 查 PG 但计划已写「PG 不可用 → 返回暂无数据」+ monkeypatch |
| DDL 变更先改 `_ensure_tables()` | ✅ Phase 0 无 DDL 变更 |
| 缠论参数口径变更走指纹 | ✅ Phase 0 不改口径 |
| 每 Task 可独立测试并提交 | ✅ 每个 Task 末尾有验证 + 提交步骤 |

### Rulings

- **Ruling: T4 的窗口查询落在 `KLineStore.latest_bars()`，不在 `stock_store` 写裸 SQL** — 因为 T5 要求 `stock_store.py` 改用 `KLineStore`，而 `KLineStore.query()` 是单 code 接口不支持 `QUALIFY`；把窗口查询放进 `KLineStore` 可同时满足 T4（性能）与 T5（统一连接） — 若错：T5 改 `stock_store` 时会与 T4 的裸 SQL 打架，需要返工一次。
- **Ruling: T9 的回归基准是 T6 完成后的输出，不是 Phase 0 之前** — 因为 T6 已给 K 线段加了成交额/换手，T9 的重构不得回退它 — 若错：T9 的回归测试会误报，把 T6 的改动当成回归修掉。

## 任务进度

（待填）

### Task 1 — KLineStore 往返测试
- dispatch: 2026-12-12，BASE `e0c1839`，brief `task-1-brief.md`（55 行）
- implementer agent: `agent_f0af6173-7b56-4df2-99d0-16acdbb0536e`
- 状态：运行中

### Task 1 — KLineStore 往返测试（完成）
- implementer 被中止；controller 核对事实、提取 `tmp_db_path` 到 `conftest.py` 后提交
- 提交 `ce78078`（BASE `e0c1839`），4 passed
- review 已派发（并行批 1）

### 并行批 1（2026-12-12）
| 角色 | 任务 | agent | 状态 |
|---|---|---|---|
| reviewer | T1 review | `agent_4b7d22f6` | 运行中 |
| implementer | T2 水位判定边界测试 | `agent_bbc84aba` | 运行中 |
| implementer | T3 数据校验拒绝用例 | `agent_d4637ba8` | 运行中 |
| implementer | T4 修 stock_store 取全部行 | `agent_589bda81` | 运行中 |

文件冲突检查：T2/T3 新建不同测试文件；T4 改 `KLineStore.py`+`stock_store.py`；T1 review 只读 → 无冲突

### Task 1 — 完成
- review：✅ Approved，无 Critical/Important；4 个 Minor（check_dtype=False / query 过滤覆盖 / 计划文档混入提交 / RED 无留痕）
- Ruling: RED 无留痕接受 — implementer 被中止，补测试场景的 RED 是 collection error，controller 已在 report 说明 — 若错：仅缺一份日志，不影响结论
- GREEN 原始输出已补存 `task-1-green.log`
- Ruling: Minor 不修（不阻塞）— 后续如改该文件顺手去掉 `check_dtype=False`

### Task 3 — 完成实现，review 进行中
- implementer 提交 `452faab`（BASE `ce78078`），4 个用例，`tests/DataAPI/` 全包 8 passed
- reviewer: `agent_443bf4c4`（并行批 1）
- review package: `review-ce78078..452faab.diff`（3744 bytes，仅本任务文件）

### Task 4 — DONE_WITH_CONCERNS，按 handling-reports 处理
- 提交 `23e88d6`（父 `2c15a9d`），focused 3 passed；回归 201 passed / 47 skipped
- Concern 1 `close or 0`：**核实为遗留行为**（`ce78078` 中即 `close or 0`），非本任务引入 → 记录为已知技术债，不在 T4 修（改它会改变调用方语义，属于独立任务）
- Concern 2 单次查询失败返回 `{}`：与旧的「首查全有或全无」一致 → 接受
- Concern 3 新增 `tests/WebAPI/conftest.py`：`tmp_db_path` 在 `tests/DataAPI/conftest.py` 不跨包可见 → 合理
- Ruling: `close or 0` 保留 — 本任务是性能修复，不改返回语义；全局约束「缺失用 None」的存量违例另行处理 — 若错：调用方拿到 0 而非 None，与改造前行为相同，无新增风险

### Task 3 — 完成
- review: ✅ Approved，无 Critical/Important；3 个 Minor（high<low 用例无法单独隔离冗余子句 / 缺合法构造正例 / warnings==[] 耦合实现）
- Ruling: Minor 不修 — 不阻塞；若后续允许改实现可删 `high < low` 冗余子句

### Task 2 — 完成
- review: ✅ Approved，无 Critical/Important；2 个 Minor（`test_daily_returns_none_before_close` 名不符实 / fixture 返回值未用）
- Ruling: 测试名保持 — 名称由简报逐字强制，docstring 已消歧，行为断言正确；后续在计划层面统一改名（改成 `..._falls_back_to_previous_session_before_close`）

### Task 4 — 完成
- review: ✅ Approved，无 Critical/Important；5 个 Minor（conftest 重复 / 空 codes 用例守不住旧实现 / latest_bars 缺直接单测 / DUCKDB_PATH 提升为模块级 / 单次查询失败丢全部 codes 属计划强制取舍）
- 确认：`latest_bars` 签名与窗口 SQL 符合裁决、`stock_store` 无裸 SQL、`or 0` 保持、无新增 0 替代 None
- Ruling: Minor 不修 — 不阻塞；DUCKDB_PATH 模块级绑定已确认无现有测试依赖 `config.DUCKDB_PATH` 打补丁

### Task 6 — DONE_WITH_CONCERNS
- 提交 `2b8d460`
- Concern：brief 只列 `chan_structure.py`，但该函数消费的是 `serializer._serialize_klines` 产出的字典，原实现丢弃了 `turnover`/`turnover_rate`；只改渲染层是死代码 → implementer 在 `WebAPI/serializer.py` 做了纯增量改动（仅非 None 时追加键）
- Ruling: 接受范围扩展 — 不加 serializer 的键，任务目标（LLM 看到成交额）达不到；改动为纯增量、不改变既有键 — 若错：serializer 多两个可选键，消费方按 `dict.get` 读取，不影响现有路径
- review 需覆盖 `serializer.py` 的改动

### Task 6 — review 已派发
- package `review-23e88d6..2b8d460.diff`（7258 bytes，3 文件：chan_structure/serializer/test）
- reviewer `agent_a199151e`，重点检查 serializer 扩展是否纯增量、是否影响 `/api/klines` 消费方

### Task 7 — 已派发
- implementer `agent_cf6bf593`
- 文件：`agents/tools/signal_outcome.py`（新建）+ `agents/registry.py` + `agents/runner.py` + 测试
- 与 T5/T6 无文件冲突

### Task 5 — 完成实现，review 已派发
- 提交 `669f864`（BASE `2b8d460`），5 文件：chan_service / monitor_store（4 处）/ routers/stocks / signals/kl_reader / 新测试
- 全量 `tests/`：732 passed / 186 skipped，0 失败
- `stock_store.py` 按裁决未改（T4 已处理）
- reviewer `agent_35e1971c`，重点：锁自旋复用、doctor 探测共享 `_connect`、签名/返回值不变

### Task 6 — 完成
- review: ✅ 通过，无 Critical/Important；4 个 Minor（段标题「OHLC 摘要」已含 V/额/换手 / 键名字面量重复 / 浮点未取整 / serializer 体积增至整段历史）
- reviewer 确认：serializer 扩展纯增量（字符串键、float 值、无精确键断言、前端无引用）、数据真实可达 prompt、签名与裁剪常量未动
- Ruling: Minor 不修 — 不阻塞；键名统一与浮点取整留作后续清理

### Task 9 — 已派发
- implementer `agent_7da88cc5`
- 文件：`agents/tools/chan_structure.py` + `tests/WebAPI/test_context_sections.py`
- 关键：回归基准是 **Task 6 之后**的输出（含成交额/换手），不得回退；产出 `ContextSection` / `SECTIONS` / 签名不变的 `build_structure_context`
- 与 T7（registry/runner/signal_outcome）无文件冲突

### Task 7 — 完成实现，review 已派发
- 提交 `c27b3f4`（BASE `669f864`），5 文件：registry/runner/signal_outcome/signal_store/测试
- 4 passed；`tests/WebAPI` 691 passed / 151 skipped
- 分层说明：聚合 SQL 落在 `signals/signal_store.py::outcome_summary`（brief 未列，与既有 `stats()` 同层）→ 待 reviewer 判断
- reviewer `agent_abd1c1ce`

### Task 8 — 已派发
- implementer `agent_fbf4ebbf`
- 文件：`agents/registry.py`、`agents/runner.py`、新 `agents/tools/multi_level.py`、新测试
- 与 T9（chan_structure）无冲突；T7 已提交故 registry/runner 可续改

### Task 5 — 完成
- review: ✅ Approved，无 Critical/Important；6 个 Minor
- 关键确认：6 处裸连接已清零（grep 仅剩 docstring）、签名/返回值/失败开放/DB 缺失守卫逐处保持、`stock_store.py` 恪守 ruling 未动、测试用真实锁中文文案驱动真实重试次数
- Minor 关注：`kl_reader.py:63,104` 的 `_store()` 在 try 外（窄口径，仅 import 失败逃逸）；`stocks_status` async 端点内自旋最长 ~6.3s 阻塞事件循环；`monitor_store` 的 `with KLineStore` 是空操作易误读
- Ruling: Minor 不修 — 不阻塞；async 阻塞与 `_store()` 位置留作后续优化（Phase 1 换源后锁窗口会变长，届时再看）

### Task 8 / Task 9 — 完成实现
- T8 提交 `db82b04`（BASE `c27b3f4`），4 passed；与 T7 同模式注册四张表
- T9 提交 `f1548c6`（BASE `db82b04`），4 新用例 + T6 的 2 用例全绿；全量 744 passed / 186 skipped
- T9 决策：预算单位 1 token = 1 字符，总预算 = 各段 budget 之和（默认 4400 字符 > 实际 2454）；逐字回归基准取自 Task 6 后输出
- ⚠️ T9 concern：`Debug/test_agent_tools.py` 的注册表白名单断言因 T7/T8 新增工具而过期（该文件不在 pytest 范围，属手工脚本）→ 待整分支 review 后统一修
- reviewer：T8 `agent_bb19ff2d`；T9 待派

### Task 7 — fix round 1/5 启动
- review: ❌ Needs fixes（1 Important + 3 Minor）
- **Important-1**：`bsp_type` schema 宣传「2B/3S」，但 `signal_event.type` 存原始枚举（`2/2s/3a/3b/1p`），`e.type = %s` 精确匹配永远 0 行 → 向 LLM 谎报「暂无」
- 修复方向：`kind=='bsp'` 且给了 `bsp_type` 时用 `bsp_store.resolve_bsp_type()` 取枚举集合 + 方向约束，改 `e.type = ANY(%s)`
- Minor deferred（不进入 loop，留给整分支 review 分诊）：
  - `Task 7: minor (deferred): kind 非字符串抛 AttributeError — signal_outcome.py:84`
  - `Task 7: minor (deferred): 8000 上限与红线测试偏空 — 未断言截断发生`
  - `Task 7: minor (deferred): 测试不校验 SQL 语义`
- resume implementer `agent_cf6bf593`

### Task 8 — 完成
- review: ✅ Approved，无 Critical/Important；4 个 Minor
- Minor deferred：
  - `Task 8: minor (deferred): code/periods 非字符串时抛 AttributeError/TypeError，偏离失败开放风格`
  - `Task 8: minor (deferred): 截断是字符级前缀，可能切半最后一个周期`
  - `Task 8: minor (deferred): 未覆盖空 code/空 periods/字符串 periods/恰好 8000 边界`
  - `Task 8: minor (deferred): TOOL_SPECS 描述词表少列 1h/D/W/M，与实际校验不一致`

### Task 9 — fix round 1/5 启动
- review: ❌ Needs fixes（2 Important + 5 Minor）；reviewer 独立验证**产品代码重构正确**（逐字 byte-identical 已手工核对）
- **Important-1**：回归 fixture 不含 Task 6 的 `turnover`/`turnover_rate`，删掉 `_fmt_kline` 的字段循环测试仍绿 → 未保护 brief 裁决要求保护的行为
- **Important-2**：测试隐式绑定 UTC+8（`_fmt_ts` 用 local time，`_EXPECTED` 硬编码 CST）→ 在 UTC/其它时区 CI 上整片失败
- Minor deferred：
  - `Task 9: minor (deferred): budget_tokens 不约束自身段；首段单独超预算会返回空串（fail-closed）`
  - `Task 9: minor (deferred): 类型检查在 try 块外，render 返回非 str 会抛 TypeError`
  - `Task 9: minor (deferred): 预算边界（恰好等于预算）与空 SECTIONS 未测`
  - `Task 9: minor (deferred): 「注册即可加段」说法略夸大（中文序号烘焙在 render 里）`
  - `Task 9: minor (deferred): 预算统计漏算 join 的 "\n"`
- resume implementer `agent_7da88cc5`

### Task 7 — fix round 1/5 完成，结项
- `Task 7: fix round 1/5 (3 addressed, 0 open — bsp_type 标签解析 + kind 容错 + SQL 语义断言; commits 0cd33dc)`
- re-review 确认：`2B→["2"]+buy`、`3S→["3a","3b"]+sell`、`e.type = ANY(%s)`、schema 描述同步、entry* 伪类型显式拦截返回引导提示
- 无新增 Critical/Important；`outcome_summary` 签名变更的唯一调用方已同步
- 残留 Minor（非回归）：`_resolve_type_filter` 不做大小写归一（`2b`/`3s` 仍查不到），与既有 `query_bsp` 语义一致
- **Task 7: complete (commits c27b3f4..0cd33dc, review clean after fix round 1)**

### Task 9 — fix round 1/5 完成，re-review 已派发
- fix 提交 `aba1bf9`（BASE `0cd33dc`），仅测试文件
- Important-1：两根假 K 线加额/换手（一根齐全、一根省略），变异验证删除后回归转红
- Important-2：期望行时间戳改用 `_fmt_ts` 插值；`TZ=UTC` / `TZ=EST5` 均 4 passed
- 全量 744 passed / 186 skipped
- re-reviewer `agent_7f5795e9`

### Task 9 — fix round 1/5 完成，结项
- `Task 9: fix round 1/5 (2 addressed, 0 open — 回归基线补 T6 字段 + 解除 UTC+8 绑定; commits aba1bf9)`
- re-review 确认：两根假 K 线含额/换手（一根省略）、时间戳全部改 `_fmt_ts` 插值、变异可红、时区无关
- 新增 minor（不阻塞）：`_fmt_ts` 自身格式回归不再被基线捕获（插值方案的固有取舍）；`_HEAD` 字面量重复
- **Task 9: complete (commits f1548c6..aba1bf9, review clean after fix round 1)**

### 全部 9 个任务完成
- T1 `ce78078`、T2 `2c15a9d`、T3 `452faab`、T4 `23e88d6`、T5 `669f864`、T6 `2b8d460`、T7 `c27b3f4`+fix `0cd33dc`、T8 `db82b04`、T9 `f1548c6`+fix `aba1bf9`
- 分支范围 `e0c1839..aba1bf9`

### 整分支 review — 已启动（用户要求 EB-MiniMax-M4）
- 会话 `sess_eeeec8b5-...`（model `new-provider/EB-Minimax-M4`）
- 报告目标：`.superpowers/sdd/2026-12-12-phase0-安全网与零成本收益/final-review.md`
- 已把 deferred minors 清单交给它分诊

### 整分支 review 完成（EB-MiniMax-M4）
- 报告：`final-review.md`；范围 `e0c1839..aba1bf9`（11 commits / 26 文件 / +1817 −202）
- 独立复跑：744 passed / 186 skipped；工作树干净；关键约束逐条核对无违例
- **Critical 0 / Important 5 / Minor 18**
- 合并前必修 3 条：I-1（stocks_status async 阻塞）、I-5（Debug 脚本已实测转红）、预算机制不生效（deferred #5）
- reviewer 建议同批：I-2（periods 无上限）、I-3（prompt 未更新，新工具不会被用）
- I-4（/api/klines 体积）建议换源前处理 → 本轮一并做
- 其余 14 条 deferred 合并后处理

### 整分支 fix wave — 派发（一轮，非逐条）
- 范围：I-1、I-2、I-3、I-4、I-5 + 预算机制重构

### 整分支 fix wave — 完成，scoped re-review 已派发
- 提交 `df88ed7`（BASE `aba1bf9`），10 文件 +342/−39
- 全量 752 passed / 186 skipped（+8 新用例，零回归）；`Debug/test_agent_tools.py` ALL PASS
- 6 项全修：I-1 async、I-2 periods 上限+去重、I-3 prompt+免责声明、I-4 serializer 开关、I-5 Debug 白名单、M-1 预算机制
- 实现者的 3 处合理偏离：
  - I-2 上限判断放在 KL_TYPE 去重之后（5 别名对应 4 级别时不误拒）
  - I-4 额外剥离 agent 链路写缓存的两个键（否则缓存命中会带回）
  - I-5 额外同步过期的 `TOOL_MIN_ROLE` 断言
- reviewer `agent_1ec104e2`
