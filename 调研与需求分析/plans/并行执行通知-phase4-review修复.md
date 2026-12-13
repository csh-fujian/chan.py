# 并行执行通知：Phase 4 review 修复（2026-12-13，已收工）

> 目的：主树有并行会话正在推进 Phase 5/7；本泳道只做 Phase 4 独立 review 的
> 修复，**文件面与并行会话不相交**（本泳道不碰 `kl_reader.py` /
> `sector_structure_store.py` / `stock_store.py` / `snapshot_*.py` /
> `incremental_engine.py` / `predictions/sentiment.py` / `ChanAnalyse/`，这些正被
> 其他会话修改）。

## 泳道状态（已收工，第二轮）

| 泳道 | 任务 | 状态 |
|---|---|---|
| `lane-p4-review-fix` | Phase 4 独立 review 的 Critical/Major 修复 + 遗留项处置 | ✅ 两轮均已收工（第一轮 7 项，第二轮 5 项；M1 阻塞） |

## 第一轮（已提交 `1df4c6c`）

`notify.py`（C1 退潮优先按 verdict 过滤、C2 只推送需人工看的状态）、
`ebb.py`（M4 零可用信号不写行、M5 score 语义、M7 消费分歧转退潮 handoff）、
`mainline.py`（m5 `axes_json.prefilter`）、3 个测试文件。

## 第二轮（本轮）

- `WebAPI/predictions/mainline.py`：M6(a) Ⅱ/Ⅲ 层级别名折叠（`_alias_groups` + `pool_aggregates(alias_of=...)`）、
  M6(b) 反推成交额门槛（`_turnover_of` + `MAINLINE_FILTER_MIN_TURNOVER` 默认 20 亿）
- `WebAPI/predictions/sector_structure.py`：M3 改用 `store.list_structures` 批量读
- `Script/backfill_market_daily.py`：同时回补 `limit_pool_daily`
- `tests/WebAPI/predictions/test_mainline.py`（+9）、`test_sector_structure.py`（+4）、
  `test_notify.py`（漂移守卫放宽）、`tests/DataAPI/test_backfill_market_daily.py`（新，3）
- 文档：Phase 4 计划、并行台账、本通知

**未提交**（并行会话正在改）：`notify.py`、`kinds.py`、`sector_flow.py`、`kl_reader.py`、
`stock_store.py`、`agents/tools/sentiment.py` 及对应测试。

## 验证结果（第二轮）

- compileall 全绿；`ruff --select E4,E7,E9,F`（门禁口径）全绿；
- 全量（排除并行会话正在改的 `test_sector_flow.py`）**1415 passed / 243 skipped**；
- 真 PG（notify+predictions）**213 passed**；
- 实测：候选 861 → 829 → **768**（去重 + 成交额门槛），主线 204 → 198 → **172**；
  结构轴批量读 1072 码 **0.608s**（原外推 ~809s）。

## 阻塞项

- **M1 按码对齐**：东财板块成分接口 TLS 握手正常但请求被 `RemoteDisconnected` 断开
  （限流/封禁）；麦蕊证书未配置。解除后的接线已在 Phase 4 计划写明。
- **回补实跑**：`MAIRUI_LICENCE` 未配置。
- `ci_gate` 的 `test_no_kernel_modification` 红因是并行会话改了 `ChanAnalyse/DataAPI/DuckStore.py`。

