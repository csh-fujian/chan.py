# 并行执行通知：Phase 4 review 修复（2026-12-13，已收工）

> 目的：主树有并行会话正在推进 Phase 5/7；本泳道只做 Phase 4 独立 review 的
> 修复，**文件面与并行会话不相交**（本泳道不碰 `kl_reader.py` /
> `sector_structure_store.py` / `stock_store.py` / `snapshot_*.py` /
> `incremental_engine.py` / `predictions/sentiment.py` / `ChanAnalyse/`，这些正被
> 其他会话修改）。

## 泳道状态（已收工）

| 泳道 | 任务 | 状态 |
|---|---|---|
| `lane-p4-review-fix` | Phase 4 独立 review 的 Critical/Major 修复 | ✅ 已收工（7 项已修，9 个新用例） |

## 本泳道只改这些文件

- `WebAPI/predictions/notify.py`（C1 退潮优先按 verdict 过滤、C2 只推送需人工看的状态）
- `WebAPI/predictions/ebb.py`（M4 零可用信号不写行、M5 score 语义、M7 消费分歧转退潮 handoff）
- `WebAPI/predictions/mainline.py`（m5 `axes_json` 记录预筛规则与通过依据）
- `tests/WebAPI/predictions/test_notify.py`、`test_ebb.py`、`test_divergence.py`（补用例）
- 文档：Phase 4 计划、并行台账、本通知

## 验证结果

- `ruff --select E4,E7,E9,F`（门禁口径）全绿；compileall 全绿；
- `tests/WebAPI/predictions` **126 passed / 14 skipped**；
- 真 PG（`tests/WebAPI/notify` + `tests/WebAPI/predictions`）**192 passed**；
- 3 次变异复验全部转红（去掉「昨日分歧」前置 / 退潮优先不过滤 verdict / 零可用信号仍写行）；
- 真实数据实测：可推送通知 **861 → 204**，退潮单日序列 **0 行**。

> ⚠️ `ci_gate` 当前 1 failed（`test_no_kernel_modification`）：红因是**并行会话**
> 未提交改了 `ChanAnalyse/DataAPI/DuckStore.py`，与本泳道无关。

## 明确不在本泳道处理（需数据/口径裁定）

- M1 概念板块成分缺失（`stock_industry.sector_type` 全 NULL，属 Phase 2 Task 2.5 数据缺口）
- M2 cluster 的 None/0 语义（需按板块查成分，现有 memberships 只覆盖池内个股）
- M3 结构轴批量读取的连接风暴（需 `sector_structure_store` 的批量读，该文件正被并行会话修改）
- M6 预筛保留 80%（改阈值会改变已交付的判定口径，需单独裁定）
- M8 `validate_mainline` 样本数 0（数据阻塞）

