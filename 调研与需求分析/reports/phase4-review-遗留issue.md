# Phase 4 review 遗留 issue 清单（2026-12-13）

> 来源：对 `a97b4a2`（m3/m7/m8）与 `e107680`（m4 / M1 缓解）的独立复审。
> 本文件按仓库既有约定放在 `reports/`（与 `phase3-final-review.md` 等同）；
> **未创建 GitHub issue**（对外操作，且本机 git HTTPS 不可用）。
>
> 结论：3 条已修并各自做了变异验证；1 条（M1）是外部限流，未修。

---

## I-1　分歧「丢弃汇总」只覆盖 1/4 的丢弃路径

**严重度**：Minor（可观测性；4.3 当前因数据阻塞跑不起来，属潜在）

**位置**：`WebAPI/predictions/divergence.py`（`a97b4a2` 引入的 `skipped` 计数器）

**问题**：`_compute` 有 4 个 `continue` 丢弃点，但只有最后一个（else「无明确规则可套」）
计入 `skipped`：

| 行 | 丢弃原因 | 是否计入 |
|---|---|---|
| `:180` | 四项判定有 `None`（池摘要缺封成比或炸板率） | ❌ |
| `:182` | 当日板块行缺净流入 | ❌ |
| `:192` | 封成比/炸板率/炸板次数缺失 | ❌ |
| `:250` | 无明确规则可套（else） | ✅ |

于是日志「N 个板块无明确规则可套，未写状态行」会**低估**实际丢弃数——而前三条恰恰
是「数据缺失」类，在 4.3 真能跑起来时最可能报 0 却实际丢了几百个。

**修复**：单计数器换成 `dropped: dict[str, int]` 按原因分类，4 个丢弃点各调
`_drop(reason)`；末尾汇总改为

```
分歧判定：{总数} 个板块未写状态行（{原因1} {n1}、{原因2} {n2} …）
```

**验证**：`test_dropped_summary_covers_data_missing_paths`；变异验证——把三条
`_drop` 去掉后该用例变红（`1 failed, 12 passed`）。

---

## I-2　m7 的测试不具判别力

**严重度**：Minor（测试质量）

**位置**：`tests/WebAPI/predictions/test_divergence.py::test_unmatched_sector_is_logged`

**问题**：原断言 `any("无明确规则" in record.message)`。但逐板块日志
「分歧判定：%s/%s 无明确规则可套…」在 `a97b4a2^` 就已存在（父提交 `:242`），
**该测试在改动前同样通过**，没有钉住 m7 新增的汇总计数。

**修复**：改为断言汇总行本身（`"个板块未写状态行"`）并校验分类计数
（`"无明确规则可套 1"`）。

**验证**：变异验证同 I-1（去掉汇总后两个新用例都红）。

---

## I-3　m1 通知去重：改 `today_only=False` 会踩全表扫描

**严重度**：Major（生产通知路径的性能悬崖；修法本身只有一行）

**位置**：`WebAPI/predictions/notify.py`、`WebAPI/notify/route_store.py`

**问题**：

1. `notify.py` 仍用 `has_ok_delivery(event_key, today_only=True)`。`event_key` 已含
   `trade_date`，「同一事件是否已成功投递过」与投递发生在哪一天无关；`today_only=True`
   会让**跨零点重跑**（如 00:30 补跑前一交易日）把同一事件**再推一遍**。
2. 改成 `today_only=False` 后，查询变成 `WHERE event_key=%s AND status='ok' LIMIT 1`，
   而 `notify_delivery` **没有 `event_key` 索引**（只有
   `idx_notify_delivery_created` 与 `idx_notify_delivery_channel_status`）→ **全表扫描**，
   且是**每个事件扫一次**（Phase 4.5 每天约 200 个事件）。表按「事件 × 渠道 × 接收人」
   增长，量级会到每天数千行。

**修复**：

- `notify.py`：调用改 `today_only=False`，并更新 docstring 与日志文案
  （「今日已成功投递」→「已成功投递过」）。
- `route_store._DDL` 新增
  `CREATE INDEX IF NOT EXISTS idx_notify_delivery_event_key ON notify_delivery (event_key, status)`
  （幂等；存量库由 `ensure_tables()` 惰性补建）。
- `WebAPI/update-win.sql` / `update-mac.sql` 同步补同一条索引——这两个文件各自带一份
  `notify_delivery` DDL，保持「`_DDL` 与 SQL 文件逐字一致」的既有约定。

**验证**：
- `test_dedup_checks_all_history_not_only_today`（钉住调用参数 `today_only=False`）；
  变异验证——改回 `True` 后该用例变红（`1 failed, 15 passed`）。
- `test_event_key_index_exists_for_all_history_dedup`（真 PG，查 `pg_indexes`）；
  变异验证——从 `_DDL` 去掉索引后该用例变红（`1 failed, 7 passed`）。
- 既有 `test_route_store.py` 已覆盖 `has_ok_delivery` 的 `today_only` 语义本身
  （昨天的成功记录 `today_only=True` 不可见、`today_only=False` 可见）。

---

## I-4　M1 按码对齐（外部阻塞，未修）

**严重度**：Major（概念板块「涨停聚集轴」恒 `None`，824/861 判定退化为两轴）

**现状**：

- 东财板块成分接口 TLS 握手正常但请求被 `RemoteDisconnected` 直接断开（限流/封禁，
  非网络不通）；台账里的低频探测仍在跑，**不绕过**。
- **麦蕊替代路径已实测排除**（证书可用后做的）：`/hszg/list/` 1464 节点、节点名是
  路径式；`/hszg/gg/{leaf}/` 成分接口可用但码空间是 `sw_*/gn_*/hangye_*` 而非
  `BK####`；按名称（取末段）对齐只能覆盖概念 299/911 = 33%、行业 5/109 = 4.6%，
  部分覆盖会制造「有的板块有 cluster 轴、有的没有」的不一致（正是 M2 要避免的）。
- `e107680` 的 `axes_available_count` / `axes_total` 是**缓解**：让消费方能看见
  「只有 2/5 轴」，不是解决。
- M2（cluster 的 None/0 语义）与 m2（`hy` 8 字节截断漏配 15/72）都挂在它下面。

**解除后的接线（已明确，勿再重新设计）**：东财成分落 `stock_industry`
（`sector_type ∈ {concept, csrc_industry}`、`sector_code = BK####`，与 `sector_daily`
同码）→ `mainline.pool_aggregates._keys_of` 从「按板块名匹配」改为**按 `sector_code`
直接 join**，删除 `name_index` 与 `hy` 兜底。

---

## 附：文档陈旧一处

Phase 4 计划「遗留」表里 M1 的阻塞原因仍写「麦蕊证书未配置」——证书已配置、
麦蕊路径已实测排除。`767d596` 只更新了「第二轮」表，未同步遗留表。
