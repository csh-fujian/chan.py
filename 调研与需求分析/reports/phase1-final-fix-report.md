# Phase 1 整分支 review fix wave 报告

- **范围**：整分支 review（EB-MiniMax-M4）裁定的 7 项（C-1、I-1…I-6）+ 4 项文档（M-1、M-7、M-10、M-11）。
- **工作区/分支**：`E:/CodingWork/01csh/chan.py/.worktrees/phase1-mairui`（`phase1-mairui`）
- **结果**：全部完成；全量测试 **923 passed / 212 skipped**（基线 904 passed，新增 19 个用例）。
- **硬约束**：`CChan`/`CBiList`/`CSegListChan`/`CZSList`/`CBSPointList` 零改动；证书只从环境变量或剥离前缀后的 `lisence.md` 读取，未写入任何受跟踪文件/日志/测试；除 I-3 实测外测试不触网；其余 13 条 Minor 未动。

---

## C-1（Critical）catch_up 迁移前写回分钟级 QFQ —— 已修

**改动**

- `WebAPI/incremental_engine.py`
  - `list_stale_keys`：出口新增守卫——`KL_TYPE[kl_type_db].value < K_DAY.value` 且 `autype_db != "NONE"` 的键不计入 stale，并打一条 `log.error`（含示例键与 `Script/migrate_minute_autype.py` 提示）。
  - 新增 `_is_minute_kl_name()`（未知级别名按非分钟级处理）。
  - `recompute_stock` 入口新增同样的守卫（覆盖直接调用路径：CLI / router / bsp_reader），`log.error` 后返回 `None`，不再写 `bsp_index`/`chan_structure`/`chan_snapshot`/`recompute_cursor`/`pattern_signal`。
- 新增 `tests/WebAPI/test_catch_up_autype_guard.py`（3 个用例）：
  1. `list_stale_keys` 剔除「分钟级 + QFQ」，保留「分钟级 + NONE」与「日线 + QFQ」，并断言 error 日志；
  2. `catch_up` 端到端面对分钟级 QFQ 时不调用 `recompute_stock`（`scanned == 0`）且打 error；
  3. 直接调用 `recompute_stock("sz.000001","5m",autype="QFQ")` 返回 `None` 并打 error。

**覆盖测试/命令**

```text
.venv/Scripts/python.exe -m pytest tests/WebAPI/test_catch_up_autype_guard.py -q
3 passed in 1.13s
```

**偏离**：review 的 C-1 还建议把「合并后操作顺序 + T12 清理 SQL」落到受跟踪文档；本次任务把 C-1 的修法限定为「守卫 + 测试」，故未新增 runbook（见「剩余风险」）。

---

## I-1（Important）MairuiAPI 日历双真源 —— 已修

**改动**（`ChanAnalyse/DataAPI/MairuiAPI.py`）

- `_get_calendar()`：先取 `trade_calendar.get_mairui_calendar()`（PG，接口公布新一年后自动延伸），PG 不可用/抛异常时回退 `exchange_calendars` XSHG；两者都不可用保持返回 `None` 的 fail-open。
- 新增 `_with_coverage_filler(primary, filler)`：**重叠区间严格用 PG**，只用 XSHG 补 PG 起点之前 / 终点之后的 session。
  - 原因（有意偏离字面「PG 不可用才回退」）：review 自己实测 PG 日历当前只有 2025-01-02…2026-12-31（485 行），2005-2024 缺失；若在 PG 可用时完全不用 XSHG，则 2005-2024 的周/月 bar 全部退化为「保留自然周日/月末」，这是比 2027 边界更早、更大的回归。合并后 PG 仍是重叠区唯一真源，XSHG 只填 PG 尚未回填的历史/尾部。
- 兼容性核对：适配器的 `normalize_bar_time`/`_is_unfinished_period_bar` 已用 try/except 兜住 `MairuiCalendar` 越界 `ValueError`；`_completed_session` 同样在 try/except 内，2027 覆盖后正常判定、否则 fail-open。
- `IngestUtil.get_calendar` docstring 同步（原先写「MairuiAPI 仍直连 exchange_calendars」）。

**覆盖测试**（`tests/DataAPI/test_mairui_time_semantics.py`、`test_mairui_bar_filter.py`，均用真实 `MairuiCalendar` 或真实 XSHG）

- PG 日历可用时重叠区以 PG 为准（PG 故意漏 2026-12-30，断言 `is_session` 为 False）；
- PG 覆盖 2027 时 `normalize_bar_time("2027-01-10", K_WEEK) == 2027-01-08`；
- PG 只有 2025-2026 时历史周线仍归一到 2009-12-31（XSHG 补齐，不退化）；
- PG 不可用 → 返回 XSHG（`name == "XSHG"`）；PG 抛异常 → 仍回退 XSHG；
- `_completed_session` 用 PG 日历覆盖 2027 时，未走完的周 bar 被过滤、走完后正常 yield。

---

## I-2（Important）--full + mairui 清空后静默空洞 —— 已修

**改动**（`Data/download_kl.py`）

- 新增 `full_cleared` / `empty_chunks` / `failed_chunks` 状态。
- 首块成功清空全表后置 `full_cleared=True`；此后：
  - 空分块：`log.warning`「旧历史已被首块清空（该分块不会写入任何数据）」并 `empty_chunks += 1`；
  - 分块抛异常：`log.error`「清空后中断，库内仅保留此前已写入的分块」并 `failed_chunks += 1`（异常仍上抛，批量层照旧统计连续失败）。
- 函数末尾：`stats["empty_chunks"]` / `stats["post_clear_failed_chunks"]`；有任一项时输出汇总 warning。
- 首块之前的历史空分块不告警（避免 IPO 前年份刷屏）。

**覆盖测试**（`tests/DataAPI/test_download_kl_source.py`）

- 「首块成功 → 第二块为空」：断言 warning（单块 + 汇总）与 `stats.empty_chunks == 1`；
- 「首块成功 → 第二块抛异常」：断言 `error` 日志「清空后中断」。

---

## I-3（Important）HFQ 口径实测 —— 已修（映射改为 `br`）

**改动**

- `ChanAnalyse/DataAPI/MairuiAPI.py`：`_DIVIDEND_MAP[AUTYPE.HFQ] = "br"`（等比后复权），注释更新为实测结论。
- `tests/DataAPI/test_mairui_api.py`：HFQ 路径断言改为 `.../d/br/...`。

**方法**：真实证书（`文件夹记录/lisence.md` 第一行，剥离 `^[^：:]*[：:]`，只经 env 传递，不打印）；5 只 × 2010/2015/2020/2024；麦蕊 `/hsstock/history/{code}/d/{br|b}/{licence}` vs BaoStock `adjustflag=1`（`AUTYPE.HFQ`）。约 4,356 根日线，`br` 全样本 **无 ≤0 价格**。

**结论**：

- `br`：3/5 标的原始收盘价与 BaoStock 差 <0.03%；`sh.600000` / `sz.000001` 呈**整年恒定的乘性比例差**（ratio_spread ≤0.015%，仅 000001-2020 有 20.2%），即后复权基准/股改点因子约定不同（review 已知风险 #1），**归一化（按首日缩放）后形状一致**——后复权绝对价位取决于基准日，属源约定，不影响缠论结构比较。
- `b`：归一化后最大偏差 16.9%，逐年漂移，确认不是等比后复权。

**实测数值表（相对误差 = |麦蕊−BaoStock| / BaoStock）**

原始收盘价（未归一）：

| 代码 | 2010 | 2015 | 2020 | 2024 |
|---|---|---|---|---|
| sh.600000 | 30.068% | 30.065% | 30.064% | 30.065% |
| sz.000001 | 28.330% | 28.330% | 28.330% | 13.841% |
| sh.688001 | 无数据 | 无数据 | 0.0127% | 0.0217% |
| sz.300001 | 0.0148% | 0.0074% | 0.0037% | 0.0046% |
| sh.600519 | 0.00128% | 0.00096% | 0.00074% | 0.00094% |

归一化后（按各年首个共同交易日缩放）——判断形状等价：

| 代码 | br 2010/2015/2020/2024 | b 2010/2015/2020/2024 |
|---|---|---|
| sh.600000 | 0.0120% / 0.0048% / 0.0039% / 0.0087% | 1.067% / 3.996% / 6.139% / 16.862% |
| sz.000001 | 0.0011% / 0.0007% / 20.216%* / 0.0012% | 1.474% / 0.497% / 18.915% / 6.037% |
| sh.688001 | — / — / 0.0127% / 0.0260% | — / — / 0.068% / 1.646% |
| sz.300001 | 0.0148% / 0.0109% / 0.0058% / 0.0074% | 0.136% / 1.487% / 0.692% / 0.678% |
| sh.600519 | 0.0015% / 0.0005% / 0.0001% / 0.0001% | 0.879% / 2.593% / 2.530% / 3.394% |

`*` sz.000001 2020：`br` 与 `b` 同为 ~20% 年内跳变，属 BaoStock 与麦蕊在该股 2020 年除权因子上的跨源差异（已知风险），并非 `br` 口径问题；同股其余年份 `br` <0.002%。

选 (a) 而非 (b)：`br` 的等比形状已验证，保留 HFQ 可用路径；`b` 的 16.9% 偏差说明旧映射确属静默错配。

---

## I-4（Important）整周/整月无交易日产出幻影 bar —— 已修

**改动**（`ChanAnalyse/DataAPI/MairuiAPI.py`）

- `normalize_bar_time` 返回类型改为 `CTime | None`，三分支拆开：
  - 日历不可用 → 保留原始日期 + warning（fail-open，不变）；
  - 周期超出日历覆盖（早于首日/晚于末日）→ 保留 + 带边界 warning（fail-open，不变）；
  - **日历可用且覆盖该周期、但周期内无 session** → 返回 `None`，按「无交易日 = 缺口」丢弃，并记 `_warn_once`。
- `_create_item_dict`：`time is None` 时 `log.debug` 后返回 `None`（该行跳过）。
- 模块 docstring 同步（含 M-1 的「双 0 仅日线及以上」限定）。

**覆盖测试**

- `tests/DataAPI/test_mairui_bar_filter.py`：原「春节整周 fail-open」用例改为「日历可用 → 丢弃」；新增「只丢休市周、前后周仍归一」；新增 2027 PG 日历下「未走完过滤 + 走完后 yield」。
- `tests/DataAPI/test_mairui_time_semantics.py`：整周无 session 返回 `None`；覆盖前后月份但中间月无 session 的月线返回 `None`。

---

## I-5（Important）内外双层重试叠加 —— 已修

**改动**

- `ChanAnalyse/DataAPI/mairui_client.py`：`MairuiClient(retries=...)` 构造参数（默认 3），`_get_locked` 使用实例重试次数；新增 `retries` property。
- `ChanAnalyse/DataAPI/MairuiAPI.py`：
  - `CMairui.do_init(retries=...)`、`CMairui._client_retries`，客户端在「证书或 retries 变化」时重建；
  - 新增 `CMairui.relogin()`：证书与 retries 未变时复用客户端（返回 False）。
- `Data/download_kl.py`：
  - `MAIRUI_INNER_RETRIES = 0`；`init_source()` 按源初始化（mairui 传 0）；
  - `fetch_with_retry` 走 mairui 时确保 `do_init(retries=0)`（幂等；客户端已存在则复用），外层是唯一退避层；
  - `relogin_mairui` 改用 `CMairui.relogin()`，不再每次 `do_close` + `do_init`（避免重置限速状态）。

**覆盖测试**

- `tests/DataAPI/test_download_kl_source.py::test_mairui_chunk_requests_bounded_by_outer_retries`：503 全失败 + `retries=3` → 断言 HTTP 调用恰好 **4 次**（1 首发 + 3 外层），且 `CMairui._client.retries == 0`；
- `test_relogin_mairui_reuses_client_when_licence_unchanged`：断言 client 对象身份不变；
- `tests/DataAPI/test_mairui_client.py::test_retries_zero_means_single_attempt`：`retries=0` 时只 1 次请求、无退避。

---

## I-6（Important）永久异常分支泄露含证书 URL —— 已修

**改动**（`ChanAnalyse/DataAPI/mairui_client.py`）

- `raise error from exc` → `raise error from None`（`__cause__` 为空、`__suppress_context__=True`，traceback 不再打印原始 requests 异常）。

**覆盖测试**（`tests/DataAPI/test_mairui_client.py::test_permanent_error_does_not_chain_original_exception`）

- 构造含 licence 完整 URL 的 `MissingSchema`，捕获后断言：
  - `exc.__cause__ is None` 且 `str(exc.__cause__ or "") == ""`；
  - `"".join(traceback.format_exception(exc))` 不含 licence；
  - `__suppress_context__ is True`。

---

## 文档

- **M-1**（`MairuiAPI.py` 模块 docstring）：停牌规则改为「`sf=1` 全级别；**日线及以上** `v=0` 且 `a=0`」；同时补充分钟级双 0 是真实 bar（controller Ruling）。
- **M-7**（`Data/download_kl.py::detect_gaps` docstring）：改为「起点由 PG 日历数据决定（`EARLIEST_BACKFILL_YEAR=2005` 起逐年回填；不可用时回退 XSHG）」；模块 docstring 的缺口检测说明同步。
- **M-10**（`WebAPI/update-mac.sql`）：照 `update-win.sql` 追加 2026-12-12 Phase 1 T9 段——`stock` 7 个新列 + `trade_calendar` / `trade_calendar_fetch` 两表（全部幂等）。
- **M-11**（`调研与需求分析/plans/2026-12-12-phase1-数据接入底座.md`）：文件开头加更正注记「QFQ 用 `fr`（等比前复权），HFQ 用 `br`，以 `_DIVIDEND_MAP` 为准」。

---

## 全量测试

```text
.venv/Scripts/python.exe -m pytest tests/ -q
923 passed, 212 skipped in 8.75s
```

- 基线：904 passed；本次新增：C-1 3 个、I-1 4 个、I-4 3 个（含改写）、I-2 2 个、I-5 3 个、I-6 1 个，合计 19 个新用例（其中部分为改写）。
- 集成用例（真实证书/网络）仍由环境变量门控默认 skip，未在常规全量中执行。

---

## 偏离建议的地方及原因

1. **I-1 采用「PG 为主 + XSHG 仅补 PG 未覆盖区间」而非严格「PG 可用就完全不用 XSHG」**：PG 当前仅 2025-2026（review 实测），严格优先会让 2005-2024 的周/月 bar 全部保留自然周日/月末（比 2027 边界更早的回归）。重叠区严格 PG，满足「单一真源」；XSHG 只在 PG 无数据的区间生效。
2. **C-1 未新增受跟踪的合并 runbook / T12 SQL**：任务把 C-1 修法限定为「守卫 + 测试」。守卫已让误跑变成可见 error；合并顺序说明仍只存在于未跟踪的 `.superpowers/`（见剩余风险）。
3. **I-5 的 `fetch_with_retry` 预初始化包了 try/except**：证书缺失时保持原有「由拉取阶段抛出、按不可重试标记处理」的语义，不改变既有测试/错误形态；证书存在时必定把内层设为 0。
4. **I-3 的 `br` 原始价位与 BaoStock 在 600000/000001 有恒定比例差**：判定采用「归一化形状等价」（后复权绝对基准属源约定），未把已知跨源因子差异当作 `br` 口径失败。

## 剩余风险

- C-1 的合并操作顺序（迁移 DuckDB → 灌分钟线 → catch-up → 清 `chan_stable_prefix` 14 条 → 生产 PG 备份后同类清理）与 T12 清理 SQL 仍只记录在未跟踪的台账；建议合并提交说明中补一段（本次未做，避免超出任务范围）。
- PG 日历 2005-2024 的回填仍依赖麦蕊接口提供历史年份；在补齐前，适配器靠 XSHG 补齐（已测），其它读取方（`IngestUtil`）仍只看 PG。
- 其余 13 条已裁定「合并后处理」的 Minor 未动。
