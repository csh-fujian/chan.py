# Phase 1 合并运维手册（麦蕊换源）

> 这份手册是**受 git 跟踪**的，替代原来只存在于 `.superpowers/` 台账里的操作顺序（整分支 review C-1 指出：worktree 一清理，那份 runbook 就没了）。
> 生成时间：2026-12-13 ｜ 适用分支：`phase1-mairui`（`bdbebf0..9ab0ea5`）

---

## 0. 为什么需要这份手册

Phase 1 把 K 线数据源的**代码**换成了麦蕊，但**数据**还没换：

| 数据 | 现状 | 需要做的 |
|---|---|---|
| worktree DuckDB | 200 只日线、`source=mairui`、`autype=QFQ`（麦蕊 `fr` 等比前复权） | 合并后主树按同样方式灌 |
| 主树 DuckDB 分钟线 | **334,020 行仍是 `autype='QFQ'`** | 跑 `migrate_minute_autype.py` 改成 `NONE` |
| PG 分钟级结论 | worktree 侧已清理（5,843 条 QFQ） | 生产 PG 需按第 3 节 SQL 清理 |
| PG `trade_calendar` | 仅 2025-01-02 ~ 2026-12-31 | 接口每年更新后自动延伸；2027 前须关注 |

---

## 1. 合并后必须按序执行（顺序错了会撤销已完成的工作）

```
① 停服务 / 关闭日终链路
   EOD_CHAIN_ENABLED=0（避免定时任务在迁移中触发 catch-up）

② 迁移主树 DuckDB 分钟线口径
   python Script/migrate_minute_autype.py --dry-run     # 先看影响行数
   cp Data/kl_store.duckdb Data/kl_store.duckdb.bak     # 手工备份（脚本不替你做）
   python Script/migrate_minute_autype.py --yes-i-have-backup

③ 灌分钟线（麦蕊，不复权）
   python Data/download_kl.py --config Data/ingest_config.minute.json --source mairui
   # 注意：minute.json 已在 T11 批量改为 autypes=["NONE"]，defaults.autype="NONE"

④ 重算分钟级结论
   # C-1 守卫已生效：分钟级 + autype != NONE 会被 log.error 跳过
   # 所以第 ② 步没做时，这一步会报错而不是静默写回 QFQ

⑤ 清理分钟缓存键（否则旧口径缓存不会失效）
   psql "$PG_DSN" -c "DELETE FROM chan_stable_prefix WHERE kl_type IN ('K_5M','K_15M','K_30M','K_60M');"

⑥ 恢复服务 / 打开日终链路
```

> **不要跳过 ② 直接跑 ④**：C-1 的守卫会拦住（`log.error` + 跳过），不会写坏数据，但重算会产出 0 行。

---

## 2. 生产 PG 分钟级结论清理（按 T12 的同类流程）

### 2.1 先检查

```sql
SELECT 'bsp_index' t, kl_type, autype, count(*) FROM bsp_index
 WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') GROUP BY 2,3
UNION ALL SELECT 'chan_structure', kl_type, autype, count(*) FROM chan_structure
 WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') GROUP BY 2,3
UNION ALL SELECT 'chan_snapshot', kl_type, autype, count(*) FROM chan_snapshot
 WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') GROUP BY 2,3
UNION ALL SELECT 'pattern_signal', kl_type, autype, count(*) FROM pattern_signal
 WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') GROUP BY 2,3
UNION ALL SELECT 'recompute_cursor', kl_type, autype, count(*) FROM recompute_cursor
 WHERE kl_type IN ('K_1M','K_3M','K_5M','K_10M','K_15M','K_30M','K_60M') GROUP BY 2,3;
```

### 2.2 备份（必须）

```bash
PG_DSN=...
mkdir -p /path/to/phase1_pg_backup
pg_dump "$PG_DSN" -t bsp_index -t chan_structure -t chan_snapshot -t pattern_signal -t recompute_cursor \
  > /path/to/phase1_pg_backup/pg_dump_5tables.sql

# 精确行备份（回滚用）
psql "$PG_DSN" -c "\copy (SELECT * FROM bsp_index WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') AND autype='QFQ') TO '/path/to/phase1_pg_backup/minute_qfq_bsp_index.copybin' (FORMAT binary)"
# 其余四表同法
```

### 2.3 删除（事务内）

```sql
BEGIN;

-- 注意：前四表 kl_type 是 bsp 词表（'1m'…），recompute_cursor 是 DuckDB 枚举名（'K_1M'…）
DELETE FROM bsp_index
 WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') AND autype='QFQ';

DELETE FROM chan_structure
 WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') AND autype='QFQ';

DELETE FROM chan_snapshot
 WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') AND autype='QFQ';

DELETE FROM pattern_signal
 WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') AND autype='QFQ';

DELETE FROM recompute_cursor
 WHERE kl_type IN ('K_1M','K_3M','K_5M','K_10M','K_15M','K_30M','K_60M') AND autype='QFQ';

-- 核对：应为 0
SELECT count(*) FROM bsp_index WHERE kl_type IN ('1m','3m','5m','10m','15m','30m','60m') AND autype='QFQ';

COMMIT;
```

### 2.4 回滚

```bash
psql "$PG_DSN" -c "\copy bsp_index FROM '/path/to/phase1_pg_backup/minute_qfq_bsp_index.copybin' (FORMAT binary)"
# 或整表恢复（含 DROP/CREATE，仅应急）
psql "$PG_DSN" -f /path/to/phase1_pg_backup/pg_dump_5tables.sql
```

> `chan_snapshot` 单条 pickle 可达 42.8 MB，整表 dump 约 778 MB——留足磁盘。

---

## 3. 已知限制与后续关注

| 项 | 说明 | 何时处理 |
|---|---|---|
| **日历覆盖** | PG `trade_calendar` 只有 2025-2026（麦蕊接口只给当年+上年）。2027 起日线/推送已 fail-open（不会停摆），但周/月归一在 `MairuiAPI` 改用 PG 日历后会随接口延伸 | 2027 年前确认麦蕊公布 2027 交易日历；`MairuiAPI._get_calendar` 已优先 PG |
| **HFQ** | 已改 `br`（等比后复权），实测与 BaoStock `adjustflag=1` 归一化后 <0.03% | 完成 |
| **2009 年前股改点** | `fr`/`br` 与 BaoStock 在个别股改除权点因子库不同（600000 2006-05-12 单日差 22%+） | 已知限制；该窗口结构随源变，必要时单独评估 |
| **低价股量化** | 麦蕊复权值仅 2 位小数，`close<2` 的标的相对误差 1%~7% | 已知限制；影响包含关系判定 |
| **北交所** | `/hslt/list` 不返回 BJ，股池配额 0 | 若需北交所，另找数据源 |
| **双层重试** | 已收敛：`fetch_with_retry` 走 mairui 时内层 `retries=0`，只保留外层退避与 `ABORT_AFTER=10` | 完成 |
| **`chan_snapshot` 指纹** | `config_fingerprint` 不含 autype，换口径必须删除重算（不能只 relabel） | 每次换口径都要做 |

---

## 4. 合并说明里要写的话（供 commit message 引用）

> Phase 1 只完成**代码换源**。数据迁移需按 `调研与需求分析/phase1-合并运维手册.md` 的五步顺序执行；**主树 DuckDB 分钟线迁移必须在启动服务或点击「批量同步」之前完成**，否则 `catch_up` 的守卫会报错（不会写坏数据，但重算产出 0 行）。
