# 实测记录：Phase 2 接口口径裁定（Task 2.0 Step 2–4）

> 实测日：2026-12-13（周日，最近交易日 2026-12-11 周五）
> 证书：正式证书（钻石版 + Quant Pro 增强包），**不落盘、不记录、不入日志**
> 探针：`Script/probe_mairui_phase2.py`（37 端点，串行限速，licence 脱敏为 `***`）
> 原始输出：`_raw/phase2_probe.json`（date=2026-12-13）、`_raw/phase2_probe_20261211.json`（date=2026-12-11）
> 结果：**36/37 成功**；唯一失败 `lup/limit` 经重试确认是 upstream 偶发（见 §2.1）

---

## 1. 一页结论（先看这个）

| # | 问题 | 裁定 |
|---|---|---|
| Q1 | 板块码 `gn_*` vs `BK*` | **用 `BK####`**。麦蕊 `/hibk/gnbk/`、`/hizj/bk/` 的 `dm` 与东财 BK 码**同源同码**（BK0812「贬值受益」两边一致），东财 K 线可直接按此码取；申万层级另用 `sw_*`（`/hszg/list/` 的树） |
| Q2 | `t` 如何映射交易日 | **两种格式并存**：`2026-12-1115:39:57`（无空格，18 位）与 `2026-12-11 15:00:00`（有空格，19 位）。统一正则取日期前缀，忽略时刻 |
| Q3 | 5 股池回溯深度 | **≥ 1500 自然日**（2022-11-02 仍 200）。既有文档「约 30 天」**错误**，可回补数年 |
| Q4 | `vr` 封成比量纲 | `vr`/`fr` 均为**百分数原值**（×100 已在服务端算好），不除 100；`sc`=连板数、`su/eu`=封板起止毫秒时间戳 |
| Q5 | 全市场涨跌家数来源 | `/hsrl/ssjy/all/` 用 **`p` vs `yc` 自算**，并**过滤 `dm` 首位 ∈ {5,1}**（ETF/LOF/可转债）；`pc`/`ud` 有 4% 为零值，不依赖 |
| Q6 | `/hizj/lxlr/` 的 `ts` | **连续净流入天数**；但存在脏值（max=5562 天），落库需截断（>1000 置 NULL 或标记） |
| Q7 | transaction 主力净流入口径 | **`(zmbddcjzl+zmbtdcjzl) − (zmsddcjzl+zmstdcjzl)`**；`bdm*` 与 `zm*` 是同一笔两侧不能相加，`jlr*` 系列不可用（见 §2.8） |
| Q8 | 因子数 / tier / 计次 | **85 个因子 / 11 分类 / tier ∈ {free, plus, pro}**；pro tier 正式证书**实测可用**；`screen` 只认 `>` `<` |

---

## 2. 实测事实与证据

### 2.1 端点总览（date=2026-12-11）

| 组 | 端点 | 状态 | 条数 | 说明 |
|---|---|---|---|---|
| 股池 | `/hslt/ztgc/2026-12-11/` | 200 | 57 | 涨停池 |
| 股池 | `/hslt/dtgc/…` | 200 | 6 | 跌停池 |
| 股池 | `/hslt/zbgc/…` | 200 | 15 | 炸板池 |
| 股池 | `/hslt/qsgc/…` | 200 | 183 | 强势池 |
| 股池 | `/hslt/cxgc/…` | 200 | 155 | 次新池 |
| 涨跌停 | `/hsstock/lup/limit/000001/` | **404→200** | 多次 | **偶发 upstream 抽风，必须重试** |
| 竞价 | `/hsstock/lup/auction/000001/` | 200 | 21 | 近 30 日窗口按交易日返回 |
| 板块资金 | `/hibk/gnbk/` | 200 | 576 | 概念板块资金 |
| 板块资金 | `/hibk/zjhhy/` | 200 | 496 | 证监会行业 |
| 板块资金 | `/hizj/bk/` | 200 | 576 | 板块 3/5/10 日净流入 |
| 板块资金 | `/hizj/zjh/` | 200 | 496 | 行业 3/5/10 日 |
| 个股资金 | `/higg/jlr|jlrl|zljlr|zljlrl|shzlr|shjlrl/` | 200 | 5303 ×6 | 六张排名 |
| 个股资金 | `/hizj/lxlr/` | 200 | 5303 | 连续净流入 |
| 个股资金 | `/hizj/ggjd/{3,5,10,20}/` | 200 | 5303 ×4 | 阶段净流入 |
| 个股资金 | `/hizj/ggzl/` | 200 | 5303 | 3/5/10/20/60 日净流入率 |
| 资金历史 | `/hsstock/history/transaction/{code}/` | 200 | 24 | 近 30 日，**105 字段** |
| 板块归属 | `/hszg/list/` | 200 | 1464 | 板块树（层级） |
| 板块归属 | `/hszg/gg/sw_sysh/` | 200 | 48 | 成分股 |
| 板块归属 | `/hszg/zg/000001/` | 200 | 31 | 个股所属板块 |
| 板块归属 | `/hslt/sectorslist/` | 200 | 2257 | `101075.BKZS` 型 BK 指数清单 |
| 板块归属 | `/hslt/primarylist/` | 200 | 8638 | **异常：只有 `mc` 字段** |
| 板块归属 | `/hslt/sectors/{name}/` | 200 | 1 | 返回单对象而非数组，形态待查 |
| 因子 | `/factor/list/` | 200 | 85 | 含 tier 与 description |
| 因子 | `/factor/categories/` | 200 | 11 | 分类 |
| 因子 | `/factor/batch/`（POST） | 200 | — | 按 code 嵌套 |
| 因子 | `/factor/screen/`（POST） | 400→200 | — | 只认 `>` `<` |
| 因子 | `/factor/history/pe_ttm/600519/` | 200 | 365 | 日频序列 |
| 因子 | `/factor/percentile/pe_ttm/600519/` | 200 | — | 252 日分位 |
| 全市场 | `/hsrl/ssjy/all/` | 200 | 7891 | 实时快照（含非股票品种） |

### 2.2 404 / 503 语义三分（**运维关键**）

同一 HTTP 404 在麦蕊有三个完全不同的含义，抓取器必须区分：

| 场景 | 端点 | 表现 | 正确处置 |
|---|---|---|---|
| **非交易日** | 股池 `/hslt/*gc/{date}/` | 确定性 404（nginx `404 Not Found` HTML） | **不重试**，记「该日无池」 |
| **upstream 抽风** | `lup/limit/{code}/` | 随机 404，重试即 200（000001 首次 404，连续 3 次重试全 200） | **重试 2–3 次**，仍失败才记错 |
| **upstream 不可用** | `/hsstock/lup/limit/{licence}`（路由本身） | 503 `{"code":503,"message":"upstream unavailable"}` | 重试 + 告警，勿静默 |

> 实现要求：`MairuiClient` 的 `retryable` 判定需按**端点族**而非仅错误码。股池 404 不重试；`lup/limit` 404 重试。

### 2.3 股池字段全貌（`market_daily` 与 Phase 4 的原料）

```text
ztgc(涨停): dm mc zf p cje lt zsz hs zj fbt lbt zbc tj lbc hy
dtgc(跌停): dm mc zf p cje lt zsz pe hs zj lbt fba lbc zbc hy
zbgc(炸板): dm mc zdf p ztp cje lt zsz hs zs fbt zbc tj zf hy
qsgc(强势): dm mc zf p ztp cje lt zsz hs zs nh lb tj rx hy
cxgc(次新): dm mc zf p ztp cje lt zsz hs kb od ipod nh tj hy
```

- `fbt`/`lbt` = 首次/最后封板时刻 `HHMMSS`（如 `092500`）
- `tj` = 涨停统计 `"8/6"`（8 天 6 板）；`lbc` = 连板数
- `zbc` = 炸板次数；`zbc:10` 在跌停样本里出现 → 语义需与 `bu` 对齐（见 Q4）
- `hy` = 行业名（麦蕊自有分类，非申万）

**历史数据不一致（必须归一化）**：

| 时期 | `dm` 形态 | 字段完整度 |
|---|---|---|
| 2026 近期 | 纯 6 位 `000721` | 全字段 |
| 2024 以前 | **带前缀** `sz000010`、`sz000045` | 无 `fbt/lbt/zbc/tj/lbc` |

→ 归一化：`re.sub(r"^(sh|sz|bj)", "", dm)`；缺失字段按 `None`。

### 2.4 板块：三套编码 + 与东财的打通证据

| 来源 | 编码形态 | 数量 | 用途 |
|---|---|---|---|
| `/hibk/gnbk/`、`/hizj/bk/` | `BK0812` | 576 | **概念板块资金 + 东财 K 线** |
| `/hibk/zjhhy/`、`/hizj/zjh/` | `BK####` | 496 | 证监会行业 |
| `/hszg/list/`（树） | `swhy` / `sw_mt` / `sw2_480300` | 1464 节点 | 申万一级/二级层级 |
| `/hslt/sectorslist/` | `101075.BKZS`（`jys=BK`） | 2257 | 麦蕊 BK 指数代码，**与东财码不同体系，弃用** |
| `/hslt/primarylist/` | 仅 `mc`（如 `000809`） | 8638 | **数据异常，弃用** |

**打通证据（决定性）**：

```text
麦蕊 /hibk/gnbk/:  {"dm":"BK0812","mc":"贬值受益","jj":1469.55,"zdf":0.92,...}
东财 stock/get:    {"f57":"BK0812","f58":"贬值受益","f43":146955,...}
```

→ `sector_daily` 主键用 `(trade_date, sector_type, sector_code)`，`sector_code` 即 `BK####`；Phase 7 东财 K 线直接按同一码 join，**无需映射表**。

`sector_type` 取值：`concept`（gnbk）/ `csrc_industry`（zjhhy）/ `sw1`、`sw2`（申万，来自 `/hszg/list/`）。

### 2.5 时间戳与交易日

| 端点族 | `t` 实际值 | 长度 | 解析 |
|---|---|---|---|
| `/hibk/*`、`/hizj/bk`、`/hizj/zjh` | `"2026-12-1115:39:57"` | 18 | **无空格**，取前 10 位 |
| `/higg/*`、`/hizj/lxlr`、`/hizj/ggjd/*`、`/hizj/ggzl` | `"2026-12-1116:12:02"` | 18 | 同上，时刻为数据生成时间 |
| `/hsrl/ssjy/all/` | `"2026-12-11 15:00:00"` | 19 | 有空格 |
| `/hsstock/history/transaction/` | `"2026-12-11"` | 10 | 纯日期 |
| 股池 | 无 `t`，日期在 URL | — | — |

统一解析：

```python
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})")
def trade_date_of(raw: str) -> str:
    m = _DATE_PREFIX.match(raw)
    if not m:
        raise ValueError(f"无法解析交易日: {raw!r}")
    return m.group(1)
```

`t` 是**数据所属交易日**（收盘后快照），不是请求时间；周日请求返回的仍是周五数据。

### 2.6 个股资金字段有效性

`/higg/jlr/` 样本：

```json
{"t":"2026-12-1116:12:02","mc":"长鑫科技","dm":"688825","zxj":39.77,"zdf":-4.74,
 "hsl":0.0,"cje":0.0,"lczj":0.0,"lrzj":2334314240.0,"jlr":2334314240.0,"jlrl":11.55}
```

- **`hsl` / `cje` / `lczj` 恒为 0** → 不可用，不要落库也不要展示。
- 有效：`zxj`（现价）、`zdf`、`lrzj`（流入）、`jlr`（净流入）、`jlrl`（净流入率 %）。
- `jlrl` 是百分数（11.55 = 11.55%）。

`/hizj/ggjd/{N}/`：`jdjsj`（阶段均价）、`jdzdf`、`jdhsl`（恒 0）、`jdjlr`、`jdjlrl`、`jdzljlr`、`jdzljlrl`。

`/hizj/ggzl/`：`jlrl3/5/10/20/60` —— **20/60 日恒 0**（样本两只都是 0）→ 只落 3/5/10。

### 2.7 `lup/limit` 字段与量纲（Q4）

`000721` 2014-09-02 首条：

```json
{"t":"2014-09-02","su":1409625124000,"eu":1409634065000,"bu":0,"ua":82741840.0,
 "sd":0,"ed":0,"bd":0,"da":0.0,"dr":1,"vr":61.149234,"fr":6.676194,"sc":1,"dy":0,"sb":...}
```

| 字段 | 含义推断 | 量纲 |
|---|---|---|
| `su` / `eu` | 封板开始/结束（毫秒时间戳） | ms |
| `bu` | 炸板次数 | 次 |
| `ua` | 封单额 | 元 |
| `vr` | 封成比 = 封单额/成交额 | **百分数原值（61.15 = 61.15%）** |
| `fr` | 封流比 = 封单额/流通市值 | **百分数原值（6.68%）** |
| `sc` | 几板（连板数） | 板 |
| `dy` | 几天（统计窗口） | 天 |
| `dr` | 是否首板？（0/1） | — |
| `sd/ed/bd` | 跌停侧开始/结束/次数 | — |

- **回溯深度到 2014 年**（000721 首条 2014-09-02，000888 首条 2015-03-19）→ 涨停明细可回补十年。
- 单股单次调用，200 只股池日更约 200 次调用，可接受。

### 2.8 transaction 105 字段（Q7）

命名规则：`{主动|被动}{买|卖}{档位}{指标}`

| 片段 | 含义 |
|---|---|
| `zm` / `bdm` | 主动单 / 被动单 |
| `b` / `s` | 买 / 卖 |
| `td` / `dd` / `zd` / `xd` | 特大单 / 大单 / 中单 / 小单（2026-08-24 样例金额依次递减：419M > 202M > 94M > 11M） |
| `cje` / `cjl` / `cjzl` / `cjzlv` | 成交额 / 成交量 / 成交金额总量 / 量值 |
| `lj` | 累计（全部档位合计） |

**关键：`bdm*` 与 `zm*` 是同一笔成交的两侧**，官网样例（`_raw/hsdata.txt:10973`）可验：

```text
bdmbtdcje = 254,935,867 = zmstdcje    （被动买特大 = 主动卖特大）
bdmbddcje = 233,680,531 = zmsddcje    （被动买大单 = 主动卖大单）
bdmstdcje = 419,291,294 = zmbtdcje    （被动卖特大 = 主动买特大）
bdmsddcje = 202,390,171 = zmbddcje
```

→ **不能把 `bdm*` 与 `zm*` 相加**，那样买卖差恒为 0。

**主力净额裁定（2026-12-13 复核修正，覆盖本文件初版）**：

```text
main_net_inflow = (zmbddcjzl + zmbtdcjzl) - (zmsddcjzl + zmstdcjzl)
raw_main_buy    =  zmbddcjzl + zmbtdcjzl
raw_main_sell   =  zmsddcjzl + zmstdcjzl
```

等价写法（被动侧镜像）：`(bdmsddcjzl + bdmstdcjzl) - (bdmbddcjzl + bdmbtdcjzl)`。

**`jlr*` 系列不可用（初版裁定作废）**：

- `jlrcddcjzl`（特大单净额）**恒为 0**（24 个交易日全为 0）；
- `jlrddcjzl` 仅后 13/24 个交易日有值，量级（约 7×10⁶）与 `zm*` 成交额（约 3×10⁸）不匹配，
  疑为不同单位或另一数据源；
- 2026-12-11 实测：`jlrddcjzl = 6,964,005`，自算主力净额 `= -232,265,146`，**符号相反** → 非同一口径。

- 汇总字段：`cjbszl`（成交笔数总量）、`dddx`（大单动向 %）、`ddcf`、`zmbzds`/`zmszds`（主动买/卖笔数）。
- **裁定**：`money_flow_daily` 只落主力净额/买卖额与 `(trade_date, code)`，其余 100 列不落库（体积与语义都不划算）；需要明细时直连接口。

### 2.9 全市场快照（Q5）

`/hsrl/ssjy/all/`，7891 条，`t` 全为 `2026-12-11 15:00:00`：

| 指标 | 结果 |
|---|---|
| `pc == 0` | 315 条（4.0%） |
| `ud == 0` | 315 条（4.0%） |
| `pv == 0` | 52 条（0.7%） |
| `dm` 首位分布 | `5`→1135、`6`→2318、`9`→399、`1`→1097、`0`→1494、`2`→36、`3`→1412 |
| 自算（`p` vs `yc`） | up=3400 / down=4176 / flat=282 / 无价=33 |

- `5` 开头 1135 条 = ETF/LOF；`1` 开头 1097 条 = 沪市可转债/ETF → **涨跌家数必须剔除**，否则失真约 2200 只。
- 剔除后约 5659 只，与 A 股实际数量吻合。
- 不能依赖 `pc`/`ud`（有 4% 零值，且品种混杂）。

裁定：

```python
STOCK_PREFIX = {"0", "3", "6", "9"}   # 深主板 / 创业板 / 沪主板 / 北交所
rows = [r for r in all_rows if str(r["dm"])[:1] in STOCK_PREFIX and r.get("p") and r.get("yc")]
up = sum(1 for r in rows if r["p"] > r["yc"])
```

### 2.10 因子体系（Q8）

- **85 个因子**，11 分类：估值 / 质量 / 成长 / 动量 / 资金 / 信号 / 风险 / 分红 / 规模 / 情绪 / 日内。
- `tier` 三档：`free` / `plus` / `pro`。样本：`pe_ttm`=free、`ev_ebit`=plus、`graham_value`=pro。
- **pro tier 实测可用**：`/factor/history/graham_value/600519/` → 501.53（与 pe_ttm 不同源，真实计算值）。
- `batch`（POST）返回按 code 嵌套：

```json
{"code":200,"data":{"items":{"000001":{"pe_ttm":2.04},"600519":{"pe_ttm":8.84}},"trade_date":"20261211"}}
```

- `history` 365 条日频，`trade_date` 为 `YYYYMMDD` 字符串。
- `percentile` 252 日分位：`{"percentile":100,"period":252,"sample_size":252,"value":8.84}`。
- **`screen` 只认 `>` 与 `<`**；`gt/lt/gte/lte/eq/between/in/above/below/range` 全部 400 `unsupported operator`。
- **`screen` 结果可疑**：`pe_ttm > 5` 返回 `items: []`（应有大量结果）→ `page_size`/`value` 类型或额外参数未探明；**Phase 5 使用前必须再验**（已在 5.x 前置记录）。
- 计次：文档称 `batch`/`screen` 每次「计 10 次」配额。

### 2.11 `lxlr` 的 `ts`（Q6）

5303 条，`ts` 分布：min=0，max=5562，median=2791，`ts ≤ 60` 仅占 1.2%。

- 样本：长鑫科技 `ts=242`、屹唐股份 `ts=22`，对应 `jdjlr` 分别为 23.3 亿 / 20.2 亿 → 与「连续净流入天数 × 日均净额」量级吻合。
- `max=5562`（约 22 年）明显是脏值（停牌/复牌或数据源异常）。
- **裁定**：语义为连续净流入天数；落库字段 `main_streak_days`，`ts > 1000` 截断为 `NULL` 并在质量门计数。

---

## 2.12 补充实测：实时报价 / 指数 / 个股所属指数（Task 2.7 前置）

为 Task 2.7（`MairuiProvider` 直连）补测的四个端点：

| 端点 | 结果 | 说明 |
|---|---|---|
| `/hsrl/ssjy_more/{licence}?stock_codes=600519,000001` | 200，数组 | **参数名是 `stock_codes`**（不是 `codes`/`code`，传错返回 422 `no-stock-codes`）。返回 `[{"dm":"600519","p":1542,"yc":1525.52,"pc":1.0803,"ud":16.48,...}]` |
| `/hsrl/ssjy/{code}/{licence}` | 200，对象 | 单只实时；`pc`=**涨跌幅**（1.08）、`ud`=涨跌额——与 K 线的 `pc`=前收盘 是两套语义 |
| `/hsindex/list/{licence}` | 200，数组 | 指数清单 `[{"dm":"000001.SH","mc":"上证指数","jys":"SH"}, ...]` |
| `/hsindex/latest/{code}/d/{licence}` | 200，数组 | 指数日 K 最后一条 `[{"h":3634.02,"c":3629.1,"pc":3652.71,"a":851878483470.5,"t":"2026-12-11","sf":0,...}]`；`pc`=前收盘（K 线语义），涨跌幅需自算 `(c/pc-1)*100` |
| `/hscp/sszs/{code}/{licence}` | 200，数组 | 个股所属指数 `[{"mc":"上证180","dm":"000010","ind":"2002-07-01"}, ...]` |

**两个坑**：

1. **指数不能走 `/hsrl/ssjy/`**：`/hsrl/ssjy/000001.SH/` 与 `/hsrl/ssjy/000001/` 返回**同一条平安银行数据**。指数必须走 `/hsindex/*` 命名空间。
2. `/hsrl/ssjy_more` 的 `pc` 是涨跌幅（百分数），不是前收盘；与 `/hsrl/ssjy/all/` 的 `pc`（实测 4% 为 0，收盘后语义不稳）不同，**批量报价统一用 `p` vs `yc` 自算涨跌幅**。

→ 对 2.7 的结论：

- `get_quotes(codes)` 走 `/hsrl/ssjy_more?stock_codes=`（≤20 只/批）。
- `get_index_quotes()` 走 `/hsindex/latest/{code}/d/` 取最后一条 + 自算涨跌幅（**不是实时**，是日 K 最后一条；命名上要写清）。
- `get_breadth()` 可用 `/hsrl/ssjy/all/` 自算（§2.9）。

---

## 3. 对既有文档的修正（冲突项）

| 位置 | 旧说法 | 实测修正 |
|---|---|---|
| `plans/2026-12-12-phase2-…md:46` | 「5 个股池约 30 天 → market_daily 最多回补约 1 个月」 | **错**。ztgc 1500 天前（2022-11-02）仍 200 → 可回补数年；仅受「字段早期缺失」限制 |
| `plans/2026-12-12-phase2-…md:47` | 「板块资金只有当日快照」 | **正确**，确认：`/hibk/gnbk/` 无日期参数，`t` 恒为最新交易日 |
| `plans/…:42` | 板块码口径冲突待裁定 | **已裁定**：`BK####`，与东财同码（BK0812 双向验证） |
| `_raw/实测记录-正式证书.md` | 板块资金 `t` 全为同一时间戳 | 确认，且格式为**无空格** 18 位 |

---

## 4. 落地映射（Task 2.2–2.6）

| 表 | 主键 | 数据源 | 关键口径 |
|---|---|---|---|
| `market_daily` | `trade_date` | 5 股池 + `ssjy/all` + `lup/limit` 均值 | 股池 57/6/15/183/155 计数；连板高度=`max(lbc)`；封成比均值来自股池内逐股 `lup/limit`（200 只可控）；涨跌家数按 §2.9 |
| `sector_daily` | `(trade_date, sector_type, sector_code)` | `/hibk/gnbk/`、`/hibk/zjhhy/`、`/hizj/bk/`、`/hizj/zjh/` | `sector_code=BK####`；`t` 按 §2.5 解析；**只能从今日积累，不可回补** |
| `money_flow_daily` | `(trade_date, code)` | `/higg/*`（当日截面）+ `/hsstock/history/transaction/`（历史回补） | 只落 `main_net` 与 `net_rate`；`hsl/cje/lczj` 恒 0 不落；`main_streak_days` 来自 `lxlr.ts`（>1000 置 NULL） |
| `sector_map`（PG） | `(code, sector_type, industry_name)` | `/hszg/list/` 树 + `/hszg/gg/{code}/` + `/hszg/zg/{code}/` | `sector_type ∈ {sw1, sw2, concept, csrc_industry}`；`/hslt/sectorslist`、`/hslt/primarylist` 弃用 |
| `factor_daily` | `(trade_date, code, factor_id)` | `/factor/list/` 动态清单 + `/factor/batch/`（POST，50×20 分块） | tier 全可用（含 pro）；`batch` 支持历史 `trade_date`；`screen` 待 Phase 5 再验 |

**采集优先级**：`market_daily` → `money_flow_daily` → `factor_daily` → `sector_daily`（板块无法回补，越早开始积累越好）→ `sector_map`（一次性，可重复）。

---

## 5. 遗留待验（不阻塞 2.2–2.6，但需登记）

1. **`/factor/screen/` 返回空**：`>` `<` 被接受但条件疑似未生效 → Phase 5.1 前必须再探明（可能需 `value` 为字符串 / 需 `factor_ids` 复数参数 / 需付费档）。
2. **`/hslt/sectors/{name}/` 返回单对象**：URL 含中文，疑为编码或「按名称查单一板块」语义，暂不用。
3. **`/hslt/primarylist/` 只有 `mc`**：数据结构异常，弃用，Phase 4/6 不用。
4. **`sc` vs `dy` vs `dr` 的确切语义**：`sc=几板`、`dy=几天`、`dr∈{0,1}` 需 Phase 4.0（涨停池明细）时对照官网再定。
5. **`vr/fr` 是否真的 ×100**：用 `ua/cje` 手算复核（样本缺 `cje` 无法验，Phase 4.0 补）。
6. **`ts>1000` 的成因**：需抽样确认是停牌股还是脏数据。

---

## 6. 复现命令

```bash
# 环境变量只在本进程内，不落盘
export MAIRUI_LICENCE=$(head -1 文件夹记录/lisence.md | sed 's/^[^：:]*[：:]//' | tr -d '\r\n ')

# 全量探针（交易日，股池有数）
PYTHONPATH=. .venv/Scripts/python.exe Script/probe_mairui_phase2.py \
  --date 2026-12-11 --out 调研与需求分析/_raw/phase2_probe_20261211.json

# 非交易日对照（验证股池 404 语义）
PYTHONPATH=. .venv/Scripts/python.exe Script/probe_mairui_phase2.py \
  --date 2026-12-13 --out 调研与需求分析/_raw/phase2_probe.json
```

---

## 2.12.1 `/higg/zl*` 与 `transaction` 是两套口径（Task 2.4 修正）

review 指出「主力/散户」的 `/higg/*` 语义从未实测。补测 5 只样本（2026-12-11）：

| code | `/higg/zljlr/` 的 `zljlr` | `transaction` 自算主力净额 | 比值 |
|---|---|---|---|
| 600519 | 68,062,272 | 375,644,749 | 0.18 |
| 000001 | -207,088,848 | -232,265,146 | 0.89 |
| 300750 | 466,006,720 | 1,206,978,212 | 0.39 |
| 688825 | 698,120,448 | 1,100,430,422 | 0.63 |
| 600036 | -892,234,912 | -230,759,137 | **3.87** |

- 比值 0.18–3.87，**无稳定关系**；不能把两者当同一口径。
- 端点上「主力(-892M) + 散户(+279M) = -613M」也**不等于**「总净流入(-363M)」——三者不是可加拆分。
- 跨端点核对：`/higg/zljlr/` 的 `zljlr` 与 `/higg/jlr/` 的 `jlr` 仅 **62/5303**（1.2%）相等 → 确实是不同口径。

**裁定**：

- `money_flow_daily.main_net_inflow` / `retail_net_inflow` **一律由 `transaction` 自算**（当日与历史同一函数、同一口径）；
- `/higg/jlr|jlrl/` 的**总净流入**独立成列 `net_inflow` / `net_inflow_rate`，不与主力混用；
- `/higg/zljlr|zljlrl|shzlr|shjlrl/` **不再用于落库**（仅作全市场粗筛参考）。

同时修正 `trade_date` 口径：排名接口无日期参数，日期必须取每行 `t`（早期实现直接写入参，`--date` 回补会把当日截面标错日期并覆盖同键历史行）。

## 2.13 Task 2.9 索引实测（1375 万行）

在临时库构造：日线 7000 只 × 250 天 = **175 万行**、分钟 200 只 × 250 天 × 240 = **1200 万行**（比计划设想的 410 万更重）。

| 场景 | 无索引 | 有索引 | 倍数 | 判定 |
|---|---|---|---|---|
| 水位 `max(time_key) WHERE kl_type='K_DAY' AND autype='QFQ'` | 14.3 ms | 8.6 ms | **0.60×** | 变快 |
| 200 只 × 90 天窗口取数（`factors.load_bars` 形态） | 67.4 ms | 24.3 ms | **0.36×** | 变快 |
| `INSERT OR REPLACE` 1 万行 | 59.9 ms | 40.6 ms | **0.68×** | 变快 |
| 首次建索引 | — | 24.7 s | — | 一次性 |

**结论：保留索引**。与计划担心的「索引拖慢写入」相反——索引同时加速了 `INSERT OR REPLACE` 的冲突查找，三项全部改善。判据（写入退化 <30%）自然满足。

实现：`KLineStore._LAZY_INDEXES` + `_ensure_schema()`，只在写模式执行；只读模式不建（测试 `test_read_only_does_not_create_index` 钉住）。

### 2.13.1 与另一轮实测的冲突及复现裁定

另一轮并行工作（`lane-bsp-context`）在小库上测得「查询零收益、写入退化 14%」，结论是**不建索引**。为消除冲突，用同一 DuckDB（1.5.5）在两个规模上复现，并区分「索引本身」与「`ANALYZE` 统计信息」：

| 场景 | 无索引 | 有索引（未 ANALYZE） | 有索引 + ANALYZE |
|---|---|---|---|
| **A 生产股池规模**（200 只 × 250 天日线 + 200 只 × 250 天分钟 = **1205 万行**） | | | |
| 　水位 `max(time_key)` | 2.10 ms | 1.34 ms（0.64×） | 1.48 ms（0.70×） |
| 　200 只 × 90 天取数 | 25.6 ms | 10.8 ms（0.42×） | 10.3 ms（0.40×） |
| 　`INSERT OR REPLACE` 1 万行 | 102.4 ms | 36.1 ms（0.35×） | 31.4 ms（0.31×） |
| **B 全市场规模**（7000 只日线 + 200 只分钟 = **1375 万行**） | | | |
| 　水位 | 7.66 ms | 7.02 ms（0.92×） | 7.01 ms（0.92×） |
| 　200 只 × 90 天取数 | 30.0 ms | 19.3 ms（0.64×） | 20.6 ms（0.69×） |
| 　`INSERT OR REPLACE` 1 万行 | 92.0 ms | 89.8 ms（0.98×） | 47.7 ms（0.52×） |

**裁定：保留索引**。

- 两种规模下索引都不劣化，生产规模（A）收益最大；
- 「写入退化 14%」在小库（49 只、约 40 万行）上才可能出现——那是毫秒级差异，对生产无意义；
- `ANALYZE` 对 upsert 有额外收益（B 规模 89.8 → 47.7 ms），但 `KLineStore` 不在每次写入后 `ANALYZE`（灌数后一次性执行即可，记入运维手册）。
