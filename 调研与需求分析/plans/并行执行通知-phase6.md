# 并行执行通知：Phase 6 Task 6.2（2026-12-13，已收工）

> 目的：主树有并行会话正在推进 Phase 3–7；本泳道与它们的文件面只在三处**追加**
> 相交。本文件记录开工/收工状态，收工后保留备查。

## 泳道状态（已收工）

| 泳道 | 任务 | worktree | 分支 | 状态 |
|---|---|---|---|---|
| `lane-p6-institution` | Phase 6 Task 6.2 机构席位落库 + 机构行为代理 | 已删除 | 已删除（`79309c2`，已并入） | ✅ **合并 `674495e` + review 修复 `821755c`**；worktree/分支已清理 |

## 本泳道只改了这些文件

- `ChanAnalyse/DataAPI/DuckStore.py`（仅 `_TABLES` 加 `institution_seat_daily`）
- `Data/snapshot_institution.py`（新）
- `WebAPI/predictions/institution.py`（新）
- `WebAPI/signals/kl_reader.py`（仅加 `institution_seats`）
- `WebAPI/tasks/eod.py`（`POST_STEPS` 加 `institution_snapshot` / `institution_judge`；另修 `_run_snapshot_script` 字符串日期，见下）
- `tests/DataAPI/test_snapshot_institution.py`、`tests/WebAPI/predictions/test_institution.py`（新）
- `tests/WebAPI/tasks/test_eod.py`、`tests/WebAPI/tasks/test_eod_review.py`（期望序列/短路同步）
- 文档：`_raw/实测记录-龙虎榜.md`、`_raw/lhb_probe.json`、Phase 6 计划、并行台账

## 与并行会话的交集（均已按并集解）

| 文件 | 本泳道追加 | 并行会话追加 |
|---|---|---|
| `ChanAnalyse/DataAPI/DuckStore.py` | `institution_seat_daily` 表 | `limit_pool_daily` 等 Phase 4 表 |
| `WebAPI/tasks/eod.py` | 2 个步骤 + 字符串日期修复 | `sentiment_judge` / `sector_flow_judge` 等 |
| `WebAPI/signals/kl_reader.py` | `institution_seats()` | 3.3/3.4 的序列 reader |

## 验证结果

- 新增 **34 用例**；合并后 main 全量 **1320 passed / 242 skipped**，`ci_gate` 通过；
- `Debug/test_agent_tools.py` / `Debug/test_push_renderer.py` 均 `ALL PASS`；
- 真机实测：5 个确定端点 200，7 个按日期/按代码候选 422（无回补通道）；
- 真机 E2E：99 原始行 → **91 行**（8 组多标签重复折叠）；`judge` 当日 16 只全
  `样本不足` → 无突增、任务 skipped；本机 PG 写路径已单独验证并清理。

## ⚠️ 顺带修复的 Phase 2 遗留（影响所有快照步骤）

`eod._run_snapshot_script` 直接对 `trade_date.isoformat()`，而调度器传入的是
**字符串**（`run_post_chain(today: str)`）→ 真实日终链路里 `market/sector/
money_flow/factor/institution` **5 个快照步骤全部 AttributeError**。已在
`821755c` 用 `_iso_date()` 兼容并补链路级测试。**Phase 2 的“快照已验证”结论
只覆盖脚本本身，不覆盖日终接线**；其它依赖快照的复盘/判定此前在自动链路中
实际拿不到当日表。

## Phase 6 其余任务（暂停中）

截至 2026-12-13 15:10 的依赖现状：

| 任务 | 依赖 | 现状 |
|---|---|---|
| 6.1 市场风格 | Phase 3.3 ✅、**Phase 4.1 主线 ❌（正在 `lane-p4-mainline` 开发）** | 等 4.1 |
| 6.3 单股综合分析 | Phase 3.5 ✅、3.6 ✅、5.3 因子 ✅ | 依赖已就绪，按用户指示等整轮完成 |
| 6.4 复盘升级 | 3.3 ✅、3.4 ✅、**4.1 ❌**、6.1 ❌ | 等 4.1 |
| 6.5 归因升级 | Phase 3.3/3.4 台账 ✅、Phase 2 四表 ✅ | 依赖基本就绪，同样等整轮完成 |

按用户 2026-12-13 指示：依赖 Phase 3–5 的任务等其完成后再继续。

---

## 恢复执行（2026-12-13）：四条泳道已全部合入

Phase 2/3/4/5 与 4.1 完成后恢复 Phase 6 剩余四项。四条泳道均在**独立 worktree**
实现，主树只剩状态文档未提交（已先落 `938bcc9`），随后按依赖顺序合并：

| 泳道 | 任务 | 实现提交 | 合并提交 |
|---|---|---|---|
| `lane-p6-style` | 6.1 市场风格 | `775770b` | `23b6228` |
| `lane-p6-analysis` | 6.3 单股综合分析 | `63c2066` | `6d3831f` |
| `lane-p6-attribution` | 6.5 归因升级 | `093aecd` | `cb3df74` |
| `lane-p6-review` | 6.4 复盘升级 | `8f97e48` | `cbaad7f`（含 6.5，故在其后） |

**合并结果**：零冲突（共用文件 `llm_prompts.py` 的 6.5/6.4 改动是相邻不相交 hunk；`kinds.py` 的 Phase 3 与 6.1 新增也在不同 hunk）。合并后门禁 **1497 passed / 244 skipped**，`Debug/test_agent_tools.py` / `Debug/test_push_renderer.py` 均 `ALL PASS`；`eod.POST_STEPS` 中 `style_judge` 位于 `mainline_judge` 之后、`ebb_judge` 之前。

**合并后独立审查**：3 Major（6.3 路由选不到 analysis、6.3 结构工具承担因子成本、6.1 单维绕过差距门槛）+ 若干 Minor，已修 `e6edebc`；最终门禁 **1517 passed / 244 skipped**，三个 Debug 冒烟（含 `test_agent_router`）全部 `ALL PASS`。

四条 lane 的 worktree 与分支已在合并后清理，当前只剩 main 工作树。

