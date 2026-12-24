// ============================================================================
// chan.py 前端 API 类型定义
// ============================================================================

/** 通用分页响应 */
export interface PageRes<T> {
  list: T[]
  total: number
  page: number
  page_size: number
}

/** 分页查询参数 */
export interface PageQuery {
  page?: number
  page_size?: number
  keyword?: string
}

// ---------------------------------------------------------------------------
// 股票基础
// ---------------------------------------------------------------------------
export interface Stock {
  code: string
  name: string
  industries: string[]
  region: string
  concepts: string[]
  price: number
  change_pct: number
}

/** 标的详情（完整板块信息：行业/地区/概念全量展示） */
export type StockProfile = Stock

// ---------------------------------------------------------------------------
// 股票元数据（kline-stock-metadata 契约：GET /api/stocks/{code}/meta）
// ---------------------------------------------------------------------------

/** 股东户数序列项（近 1 年，按 stat_date 升序） */
export interface StockHolderPoint {
  stat_date: string
  holder_num: number | null
}

/**
 * 股票元数据 — 一次性返回，键恒定存在：
 * 空值形态：字符串 = ''、数值/日期 = null、序列 = []（可空数组）
 */
export interface StockMeta {
  // 身份
  code: string
  name: string
  exchange: string
  ipo_date: string | null
  board: string
  // A 公司档案（16 列）
  full_name: string
  en_name: string
  former_names: string
  legal_person: string
  reg_capital: string
  found_date: string | null
  website: string
  email: string
  phone: string
  fax: string
  reg_addr: string
  office_addr: string
  postal_code: string
  main_business: string
  business_scope: string
  intro: string
  // D 行情快照（8 列；快照缺失时数值为 null、snapshot_at 为 null）
  price: number | null
  total_mv: number | null
  float_mv: number | null
  pe_ttm: number | null
  pb: number | null
  turnover_rate: number | null
  main_net_inflow: number | null
  snapshot_at: string | null
  // 用户列
  tags: string[]
  notes: string
  // 股东户数近 1 年序列
  holders: StockHolderPoint[]
}

// ---------------------------------------------------------------------------
// K 线（design.md D2 序列化契约）
// ---------------------------------------------------------------------------
export interface KLine {
  timestamp: number
  open: number
  high: number
  low: number
  close: number
  volume: number
}

export interface BiPoint {
  t: number
  v: number
}

export interface Bi {
  begin: BiPoint
  end: BiPoint
  dir: 'UP' | 'DOWN'
  is_sure: boolean
  /** 末尾元素背驰判定（chan-recent-divergence-mark）；仅最后一个 bi/seg 携带，undefined = 未提供 */
  is_divergence?: boolean | null
}

export interface Seg extends Bi {
  level: number
}

export interface ZS {
  begin_t: number
  end_t: number
  low: number
  high: number
  mid: number
  level: 'bi' | 'seg'
}

export interface BspPoint {
  t: number
  v: number
  is_buy: boolean
  types: string[] // 原始枚举: '1','2','2s','3a','3b','1p'
  /** 确认状态（bsp-sure-annotation D5）：依托线段已确认为 true，依托虚段（未确认段）为 false */
  is_sure: boolean
  /** 确认阶梯（chan-bsp-ladder-change）：`'L4'` 已确认，或三轴组合值如
   *  `'L2|L2-3|L3-2'`（进度轴 | 佐证轴 | 分型轴）；null/缺失 = 未定级 */
  ladder?: string | null
  /** 用户可读分级（chan-bsp-grading）：强度分 / 强弱 / 操作建议 / 卡在哪一步。
   *  与 ladder 同源推导，前端直接展示，不重复计算。null/缺失 = 未评估 */
  grade?: {
    /** 0~100 强度分；已确认恒为 100 */
    score: number
    /** 很强 / 较强 / 一般 / 偏弱 / 很弱 */
    grade: string
    /** 操作建议（用户可读的一句话） */
    advice: string
    /** 是否已确认 */
    confirmed: boolean
    /** 卡在哪一步（未确认时才有；已确认为 null） */
    blocked_by?: string | null
    /** 免责声明 */
    disclaimer?: string
  } | null
  /** 介入点候选命中（chan-entry-point-candidate 4.4）：true = 该买卖点同时是
   *  介入点（独立信号层），图上标签合成「·介」后缀 */
  entry?: boolean
  /** 介入认定方法：'qjt' 区间套递归（方法1）/ 'aux' 辅助确认（方法2） */
  entry_method?: string | null
  /** 方法1 实际递归层数（诊断用） */
  entry_level?: number | null
}

export interface ChanResult {
  klines: KLine[]
  bi: Bi[]
  seg: Seg[]
  zs: ZS[]
  seg_zs: ZS[]
  bsp: BspPoint[]
  /** 形态信号（chan-pattern-buy-signal 任务 4.2）：后端现算，可能缺失（旧后端兼容） */
  pattern?: import('./modules/pattern').KlinePatternItem[]
}

// ---------------------------------------------------------------------------
// 买卖点记录
// ---------------------------------------------------------------------------
export interface BspRecord {
  /** 稳定记录标识（bsp-page-level-filter-and-batch-monitor D4）：由记录自身业务字段
   *  拼成的复合键（`code|kl_type|autype|bsp_date|bsp_type|B|S|time_key`），与 bsp_index
   *  的 UNIQUE 约束同构。此前是 `(page-1)*page_size+idx+1` 行号占位，会在切换查询条件后
   *  让表格 `row-key` 命中另一批记录，故批量提交依赖其稳定性。 */
  id: string
  code: string
  name: string
  industries: string[]
  bsp_type: string // 1B/2B/3B/1S/2S/L2B/L2S/PZ-B/PZ-S
  direction: 'buy' | 'sell'
  bsp_price: number
  current_price: number
  bsp_date: number
  kl_type: string
  change_pct: number
  /** 确认状态（bsp-sure-annotation）：依托线段已确认为 true（定型信号），依托虚段为 false（预览信号，可能随重算消失） */
  is_sure: boolean
  /** 确认阶梯（chan-bsp-ladder-change）：`'L4'` 已确认，或三轴组合值如
   *  `'L2|L2-3|L3-2'`；null = 未定级（非一买类型本次未接入新阶梯） */
  ladder?: string | null
  /** 用户可读分级（chan-bsp-grading）：强度分 / 强弱 / 操作建议 / 卡在哪一步。
   *  与 ladder 同源推导，前端直接展示，不重复计算。null/缺失 = 未评估
   *  （本变更前落库的存量行没有分数，不做猜测）。 */
  grade?: {
    /** 0~100 强度分；已确认恒为 100 */
    score: number
    /** 很强 / 较强 / 一般 / 偏弱 / 很弱 */
    grade: string
    /** 操作建议（用户可读的一句话） */
    advice: string
    /** 是否已确认 */
    confirmed: boolean
    /** 卡在哪一步（未确认时才有；已确认为 null） */
    blocked_by?: string | null
    /** 免责声明 */
    disclaimer?: string
  } | null
  /** 介入点候选命中（chan-entry-point-candidate）：true = 该买卖点同时是介入点
   *  （独立信号层，不改成立性/数量），列表标签合成「·介」后缀、伪类型筛选据此过滤 */
  entry_point?: boolean
  /** 介入认定方法：'qjt' 区间套递归（方法1）/ 'aux' 辅助确认（方法2）；未命中为 null */
  entry_method?: string | null
  /** 方法1 实际递归层数（诊断用）；非 qjt 方法或未命中为 null */
  entry_level?: number | null
}

export interface BspAggregate {
  industry: string
  total: number
  buy_count: number
  sell_count: number
}

// ---------------------------------------------------------------------------
// 监控
// ---------------------------------------------------------------------------
export interface MonitorItem {
  id: number
  code: string
  name: string
  industries: string[]
  bsp_type: string
  direction: 'buy' | 'sell'
  bsp_price: number
  current_price: number
  bsp_date: number
  kl_type: string
  change_pct: number
  /** 收益率：(当前价 − 买卖点价) / 买卖点价 × 100，自买卖点时间起累计涨跌；
   *  后端 DuckDB 不可用或 entry_price=0 时为 null（design D5/D8 容错） */
  current_pnl_pct: number | null
  max_profit: number
  max_drawdown: number
  status: 'monitoring' | 'completed'
  /** 分组归属（monitor-group-change：null = 未分组，存量记录零迁移即 NULL） */
  group_id: number | null
  /** 信号来源（strategy-signal-page design D6 + D14 / watchlist-page-change design D8/D11）：
   *  'chan'（默认，存量行为不变）、'strategy' 或 'watchlist'（自选页加入监控，来源列显示「自选」） */
  source_type?: 'chan' | 'strategy' | 'watchlist'
  /** 策略来源所属任务（source_type='strategy' 时随信号携带；原 instance_id 废弃，BREAKING） */
  task_id?: number
  /** 策略来源展示标签（「策略名 · 任务名 · 状态」，后端/mock 填充；chan/watchlist 来源不传） */
  strategy_label?: string
}

export interface CompletedItem extends MonitorItem {
  end_date: number
  end_price: number
  profit: number
  attribution: string
  ai_analyzed: boolean
}

/** 归因记录（POST /monitor/{id}/analyze 成功返回的真实结构，design D5） */
export interface AttributionRecord {
  id: number
  monitor_id: number
  reason_type: string
  evidence: string
  created_at: number
}

/** 归因分析结果 */
export interface AnalyzeResult {
  success: boolean
  id: number
  attribution: AttributionRecord[]
}

// ---------------------------------------------------------------------------
// 策略任务（strategy-task-redesign design D1/D5/D6）
// 命名区分：本节的 StrategyDefinition/StrategyTask/StrategySignalRow 是
// 策略引擎的「策略定义 / 任务 / 信号」三层实体（schema 驱动、任务为中心），
// 与上方选股器的 Strategy（缠论买卖点过滤器）是完全不同的概念，刻意不共用命名。
// 原实例模型（strategy_instance）废弃，统一为任务模型（BREAKING）。
// ---------------------------------------------------------------------------
/** 策略参数声明（params_schema 项）：动态渲染任务表单项
 *  （int/float → el-input-number；enum → el-select 下拉，选项集声明驱动） */
export interface StrategyParamSchema {
  key: string
  label: string
  /** 参数类型：int/float 数值区间；enum 枚举选项集（vp-entry-strategy-integration D4） */
  type: 'int' | 'float' | 'enum'
  /** 默认值（enum 参数为选项 value 字符串，如 'mean'） */
  default: number | string
  /** int/float 参数的取值区间（enum 参数无该字段，由 options 声明合法取值集） */
  min?: number
  max?: number
  /** 参数说明（strategy-task-redesign D6）：创建/编辑表单参数名旁 tooltip 悬浮文案 */
  desc?: string
  /** enum 参数的选项集（type='enum' 时必填；提交取值必须在 options[].value 内，
   *  前端拦截 + 后端 422 兜底） */
  options?: { value: string; label: string }[]
  /** float 参数输入精度（strategy-signal-outcome D12/6.9）：el-input-number 的
   *  precision；缺省按 default 小数位推导（0.05 → 2；2.0 → 1；int → 0）。
   *  展示元数据键，不参与取值校验（后端 validate_params 放行，同 desc 先例） */
  precision?: number
  /** float 参数输入步进（el-input-number 的 step）；缺省按 precision 推导
   *  10^-precision（如 0.01）；int 缺省 1 */
  step?: number
}

/** 策略状态声明（states 项）：信号生命周期状态 + 展示色（映射 badge 样式类） */
export interface StrategyStateDecl {
  value: string
  label: string
  /** 展示色声明：info→badge--info / warning→badge--warning / danger→badge--rise / success→badge--fall */
  color: 'info' | 'warning' | 'danger' | 'success'
}

/** 策略私有列声明（columns 项）：信号列表的动态列（取值先 payload[key]、
 *  无该键时回退行级字段——ret_5d/ret_10d/ret_15d/outcome 为行级绩效列、
 *  entry_ref_price 为行级 B 点价格列，均不在 payload）
 *  date/int/float → 数值与日期格式化；str → 原样字符串（如触发方式/Spring 标记）；
 *  pct → 涨跌百分比（小数 0.173 → +17.3%，正涨红 var(--rise)/负跌绿 var(--fall)、
 *  空值 '--'，strategy-signal-outcome D7）；
 *  price_pct → 合并单元格「价格 | 涨幅」（D12，如 `9.81 | +6.2%`）：
 *  价格分量取 priceKey、涨幅分量取 pctKey（均为 payload 先、行级回退的双路径），
 *  涨幅渲染规则同 pct；outcome → 成功判定 badge
 *  （success 成功绿 / failed 失败红 / pending 待定灰 / null '--'）；
 *  date_price_pct → 三值合并单元格「日期 | 价格 | 涨幅」
 *  （strategy-volume-breakout-pullback D7，如 `2025-12-09 | 45.99 | +6.9%`）：
 *  日期分量取 dateKey、价格分量取 priceKey、涨幅分量取 pctKey，
 *  涨幅渲染规则同 pct——A 日列（a_col）与 B 日列（b_col）共用该列型 */
export interface StrategyColumnDecl {
  key: string
  label: string
  type: 'date' | 'int' | 'float' | 'str' | 'pct' | 'price_pct' | 'date_price_pct' | 'outcome'
  /** price_pct / date_price_pct 列价格分量取值 key（如 'a_close'） */
  priceKey?: string
  /** price_pct / date_price_pct 列涨幅分量取值 key（如 'a_pct'） */
  pctKey?: string
  /** date_price_pct 列日期分量取值 key（如 'a_date'） */
  dateKey?: string
  /** 弹窗标记（strategy-volume-breakout-pullback D7）：'b_events' = 点击弹出
   *  多 B 级事件详情表（数据取 row.payload.b_events，任务详情行已嵌入） */
  popup?: 'b_events'
}

/** 任务股票范围来源（design D3）：'all' = 全量 A 股（默认排 ST/*ST），scope_codes 为 null */
export type StrategyTaskScopeType = 'manual' | 'watchlist' | 'bsp_query' | 'all'

/** 任务形态（design D1）：test 一次性测试 / persistent 长期任务（挂 EOD 日终调度） */
export type StrategyTaskMode = 'test' | 'persistent'

/** 任务状态（design D1）：pending 待执行 / running 执行中 / paused 已暂停 / done 已完成 */
export type StrategyTaskStatus = 'pending' | 'running' | 'paused' | 'done'

/** 策略任务（strategy_task，策略执行的原子单位：参数/范围可编辑、两种续跑、转正冻结） */
export interface StrategyTask {
  id: number
  /** 所属策略定义 id */
  strategy_id: string
  /** 用户命名 */
  label: string
  /** 用户自定义分组（纯组织性标签，无独立分组表） */
  user_group: string
  /** 当前生效参数（按定义 params_schema 校验；int/float → 数值，enum → 选项 value 字符串） */
  params: Record<string, number | string>
  /** 参数版本号（每次参数编辑 +1；信号行携带产生它时的版本） */
  params_version: number
  scope_type: StrategyTaskScopeType
  /** 显式范围：固化快照 code 列表；scope_type='all' 时为 null */
  scope_codes: string[] | null
  mode: StrategyTaskMode
  status: StrategyTaskStatus
  /** 进度：已扫股票数 / 总股票数 */
  progress_scanned: number
  progress_total: number
  /** 信号计数（列表/树节点 badge 用，后端联查返回） */
  signal_count: number
  /** 准确率（strategy-task-list-redesign：列表节点批量聚合拼装；
   *  success/(success+failed) 小数，无样本（分母 0）为 null → '--'） */
  accuracy: number | null
  created_by: string
  created_at: number
  updated_at: number
}

// ---------------------------------------------------------------------------
// 任务详情 detail_schema 积木块（design D5）
// v1 类型全集：summary / signals / per_stock / kv / timeline；
// 渲染器为 Front/src/views/strategy/detail_blocks/ 通用积木组件，按声明顺序渲染。
// ---------------------------------------------------------------------------

/** summary 块：汇总面板（进度/总数/匹配数/失败数），无附加声明字段 */
export interface DetailBlockSummary {
  type: 'summary'
}

/** signals 块：该任务信号表格（复用信号列表列声明） */
export interface DetailBlockSignals {
  type: 'signals'
}

/** per_stock 块：逐股结果表格（scope_type='all' 时后端不返回数据、前端静默隐藏） */
export interface DetailBlockPerStock {
  type: 'per_stock'
}

/** kv 块：键值摘要块，items 的取值来自 payload 聚合或任务字段 */
export interface DetailBlockKvItem {
  /** 展示标签 */
  label: string
  /** 取值来源：detail API 响应的 kv_payload 键名 */
  key: string
  /** 值格式化类型：pct = 小数转百分比（0.173 → 17.3%，绩效统计项用，
   *  strategy-signal-outcome D7：accuracy/avg_ret_* 为小数或 null） */
  fmt?: 'int' | 'float' | 'str' | 'pct'
}

export interface DetailBlockKv {
  type: 'kv'
  /** 块标题（无则缺省「策略摘要」） */
  title?: string
  items: DetailBlockKvItem[]
}

/** timeline 块：时间线（信号日期序列 + 状态演进） */
export interface DetailBlockTimeline {
  type: 'timeline'
}

/** chart 块：信号日期分布图（design D5 v1 可支持 date_histogram；当前 mock 定义未声明） */
export interface DetailBlockChart {
  type: 'chart'
}

/** detail_schema 积木块声明（联合类型，按定义声明顺序渲染） */
export type DetailBlockDecl =
  | DetailBlockSummary
  | DetailBlockSignals
  | DetailBlockPerStock
  | DetailBlockKv
  | DetailBlockTimeline
  | DetailBlockChart

/** 策略定义（代码注册，用户不可增删；表单/状态/私有列/任务详情均由声明驱动渲染） */
export interface StrategyDefinition {
  id: string
  name: string
  group_name: string
  sort: number
  /** 每项含 desc（参数说明，表单 tooltip 消费） */
  params_schema: StrategyParamSchema[]
  states: StrategyStateDecl[]
  columns: StrategyColumnDecl[]
  /** 任务详情展示声明（design D5 积木块序列；新策略注册必填） */
  detail_schema: DetailBlockDecl[]
  /** 定义下的任务树（后端联查返回，含各任务信号计数） */
  tasks: StrategyTask[]
}

/** 策略信号行（GET /api/strategy/signals 分页项；挂 task_id 维度） */
export interface StrategySignalRow {
  /** 信号行 id（PG strategy_signal.id；B 级事件弹窗接口按此查） */
  id?: number
  code: string
  name: string
  industries: string[]
  /** 信号日期（YYYY-MM-DD，闭区间筛选参数同格式） */
  signal_date: string
  /** 取值域 = 所属策略定义声明的 states */
  state: string
  is_buy: boolean
  entry_ref_price: number
  stop_ref_price: number
  /** 策略私有字段（按 columns 声明的 key 取值渲染；A/B 点过程字段
   *  a_date/a_close/a_pct/b_date/close_5d/10d/15d 亦在此，D10；
   *  过程字段缺键或越界（数据不足）时值为 null）；
   *  b_events（strategy-volume-breakout-pullback D1）为 B 级事件数组
   *  （任务详情 detail API 行嵌入，策略信号页列表行不带） */
  payload: Record<string, number | string | null | BEventRow[]>
  /** 产生该信号的参数版本（strategy-task-redesign：混合参数任务按版本归因） */
  params_version: number
  /** 信号绩效四字段（strategy-signal-outcome D1 行级独立列，非 payload）：
   *  入场日后 +5/+10/+15 日收益率（小数 0.173 = +17.3%，NULL = 数据不足/无绩效；
   *  2026-10-15 修订：7/14/30 → 5/10/15）
   *  与成功判定（success/failed/pending；NULL = 旧信号无绩效）。
   *  行级字段按 columns 声明的 ret_5d/ret_10d/ret_15d/outcome key 渲染。 */
  ret_5d?: number | null
  ret_10d?: number | null
  ret_15d?: number | null
  outcome?: 'success' | 'failed' | 'pending' | null
}

/** B 级事件行（strategy_signal_b_event 表行，strategy-volume-breakout-pullback D1）：
 *  一信号多事件 × 独立绩效（detail API 任务详情行嵌入 payload.b_events，
 *  单信号接口 /api/strategy/signals/{id}/b-events 返回全集） */
export interface BEventRow {
  /** 事件等级：B1 日线 MACD 多头 / B2 30m MACD 底背离 / B3 30m 缠论买点 /
   *  B4 日线缠论买点 / B 放量突破回调期高点 */
  b_level: 'B1' | 'B2' | 'B3' | 'B4' | 'B'
  /** 事件时间：30m 判定带时刻 'YYYY-MM-DD HH:MM:SS'，日线判定 'YYYY-MM-DD 00:00:00' */
  b_time: string
  /** 事件所属周期：'D' 日线 / '30m' 30 分钟 */
  b_kl_type: 'D' | '30m'
  price: number | null
  /** 事件日涨幅（日线收盘/开盘-1；30m 为 bar 涨幅；缠论买点事件无则 null） */
  day_pct: number | null
  /** 该事件独立绩效（基准 = 事件价格；口径同信号级 5/10/15 加权，2026-10-15） */
  ret_5d: number | null
  ret_10d: number | null
  ret_15d: number | null
  outcome: 'success' | 'failed' | 'pending' | null
}

/** 逐股结果行（strategy_task_stock_result，detail API per_stock 块数据；显式范围任务才有） */
export interface StrategyTaskStockResult {
  code: string
  name: string
  /** 是否命中策略 */
  matched: boolean
  /** 执行状态：'ok' | 'failed' */
  run_status: 'ok' | 'failed'
  /** 失败原因 / 摘要 */
  message: string
  /** matched 时冗余信号日期 */
  signal_date: string | null
  /** 该行结果产生时的参数版本 */
  params_version: number
  /** 执行时间（ms 时间戳） */
  executed_at: number
}

/** 任务详情响应（GET /api/strategy/tasks/{id}/detail，design D5） */
export interface StrategyTaskDetail {
  /** 任务行（含进度/参数/范围） */
  task: StrategyTask
  /** 汇总计数（summary 块消费：匹配/失败/进度聚合） */
  summary: {
    total: number
    scanned: number
    matched: number
    failed: number
  }
  /** kv 块取值载荷（key → 值，声明 items[].key 取值；值可为 null——
   *  绩效统计 accuracy/avg_ret_* 无样本时为 null，前端显示 '--'） */
  kv_payload: Record<string, number | string | null>
  /** 逐股结果（scope='all' 时后端不返回该键 → undefined，per_stock 块静默隐藏） */
  per_stock?: StrategyTaskStockResult[]
  /** 任务信号首页（signals 块初始数据，同信号列表分页结构） */
  signals_page: PageRes<StrategySignalRow>
  /** 所属策略定义（states/columns/detail_schema 声明随详情返回，渲染器消费） */
  definition: {
    id: string
    name: string
    group_name: string
    params_schema: StrategyParamSchema[]
    states: StrategyStateDecl[]
    columns: StrategyColumnDecl[]
    detail_schema: DetailBlockDecl[]
  }
  /** 时间线事件（timeline 块消费：信号日期序列 + 状态演进） */
  timeline: { date: string; event: string; state: string }[]
}

// ---------------------------------------------------------------------------
// 绩效
// ---------------------------------------------------------------------------
/** 绩效统计行（GET /performance/stats，按 (bsp_type, kl_type) 分组聚合） */
export interface PerformanceStat {
  /** 买卖点类型原始枚举（'2s'/'1'/…，展示由前端 bspLabel 映射） */
  bsp_type: string
  /** K 线周期分组维度（'30m'/'60m'/'D'/'W'/'M'） */
  kl_type: string
  samples: number
  win_rate: number
  avg_pnl: number
  profit_ratio: number
  /** 期望值（胜率×平均盈利 − 败率×|平均亏损|，单位 %） */
  expectancy: number
}

export interface PerformanceSample {
  id: number
  code: string
  name: string
  bsp_type: string
  /** K 线周期（'30m'/'60m'/'D'/'W'/'M'） */
  kl_type: string
  /** 信号来源（缺省视为 'chan'，与后端兜底语义一致） */
  source_type?: 'chan' | 'strategy' | 'watchlist'
  /** source_type='strategy' 时的任务 id（来源树 strategy:<id> 过滤用；原 instance_id 废弃） */
  task_id?: number
  /** source_type='strategy' 时的「策略名·任务名·状态」标签 */
  strategy_label?: string
  direction: 'buy' | 'sell'
  bsp_price: number
  end_price: number
  profit: number
  bsp_date: number
  end_date: number
  hold_days: number
  /** 归因摘要（未归因为空串/缺省） */
  attribution?: string
  /** 监控分组 id（null = 未分组；design D9 分组维度过滤用，后端缺省返回 null/0 时视为未分组） */
  group_id?: number | null
}

// ---------------------------------------------------------------------------
// 选股（phase2 后端契约：内置策略 + 运行记录 + 结果明细）
// 与上方「策略引擎」的 StrategyDefinition/StrategyTask 无关：选股是
// 一次性运行的筛选器，策略由后端代码注册（key 标识），不可增删改。
// ---------------------------------------------------------------------------
/** 策略参数选项（select / multi 参数） */
export interface ScreenerParamOption {
  label: string
  value: string
}

/** 策略参数声明：前端按 type 动态渲染表单项 */
export interface ScreenerParamSchema {
  /** 参数键（提交 params 的键名） */
  name: string
  label: string
  /** int/float → el-input-number；bool → switch；select → 下拉；multi → 多选 */
  type: 'int' | 'float' | 'bool' | 'select' | 'multi'
  /** 默认值（multi 的默认值可能为 null，表示不限） */
  default?: number | string | boolean | string[] | null
  /** int/float 的取值区间 */
  min?: number
  max?: number
  /** select/multi 的选项集 */
  options?: ScreenerParamOption[]
}

/** 内置选股策略元数据（GET /api/screener/strategies） */
export interface ScreenerStrategy {
  key: string
  name: string
  description: string
  params_schema: ScreenerParamSchema[]
  /** 参数默认值（params_schema 的 default 汇总，后端计算） */
  defaults: Record<string, unknown>
}

/** 运行状态（创建即 queued，后台任务执行中 running；任务取消/跳过也落库） */
export type ScreenerRunStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'cancelled'
  | 'skipped'

/** 选股运行记录（screening_run 行） */
export interface ScreenerRun {
  id: number
  strategy_key: string
  params: Record<string, unknown>
  universe: string
  /** 运行所属交易日（YYYY-MM-DD） */
  as_of: string
  status: ScreenerRunStatus
  task_run_id: number | null
  item_count: number
  /** 失败原因（成功时为 null / 缺省） */
  error?: string | null
  /** 创建时间（毫秒时间戳） */
  created_at: number | null
  /** 结束时间（毫秒时间戳，未结束为 null） */
  finished_at: number | null
}

/** 选股结果明细（screening_item 行；价格/涨跌幅/评分可为 null） */
export interface ScreenerItem {
  id?: number
  run_id?: number
  code: string
  name: string
  industries: string[]
  price: number | null
  change_pct: number | null
  score: number | null
  reasons: string[]
  signal_event_id: number | null
}

/** 运行详情 + 结果明细（GET /api/screener/runs/{id}） */
export interface ScreenerRunDetail extends ScreenerRun {
  items: ScreenerItem[]
}

/** 新建运行返回（POST /api/screener/runs；任务台账创建失败时接口返回 503，task_run_id 保留可空以兼容旧数据） */
export interface ScreenerRunRef {
  run_id: number
  task_run_id: number | null
}

/** 推广目标 */
export type ScreenerPromoteTarget = 'watchlist' | 'monitor'

/** 推广请求体（codes 缺省 = 该运行全部结果） */
export interface ScreenerPromoteBody {
  target: ScreenerPromoteTarget
  folder_id?: number
  group_id?: number | null
  codes?: string[]
}

/** 推广结果（幂等计数；failed 为逐只失败、未中断整批的代码） */
export interface ScreenerPromoteResult {
  added: number
  skipped: number
  failed: string[]
}

// ---------------------------------------------------------------------------
// 信号中心（GET /api/signals 契约，Task 11）
// ---------------------------------------------------------------------------

/** 信号类别（适配器 kind） */
export type SignalKind = 'bsp' | 'pattern' | 'strategy' | 'monitor'

/** 信号台账状态 */
export type SignalStatus = 'active' | 'invalidated' | 'closed'

/** 信号方向 */
export type SignalDirection = 'buy' | 'sell' | 'neutral'

/**
 * T+N 评估结果（signal_outcome 行）。
 * 未到评估期或评估失败时数值/布尔字段可能为 null（status 说明原因）。
 */
export interface SignalOutcome {
  signal_event_id: number
  /** 评估周期（1/3/5/10） */
  horizon: number
  entry_date: string
  entry_price: number | null
  eval_date: string | null
  /** 相对入场价的收益率（百分点，1.23 = +1.23%） */
  return_pct: number | null
  benchmark_code: string
  benchmark_return_pct: number | null
  /** 超额收益（百分点） */
  excess_pct: number | null
  direction_correct: boolean | null
  max_favorable_pct: number | null
  max_adverse_pct: number | null
  hit_stop: boolean | null
  hit_target: boolean | null
  /** 先触发哪一个：stop / target */
  first_hit: string | null
  status: string
}

/** 信号台账行（GET /api/signals 分页项；后端不返回股票名称） */
export interface SignalEvent {
  id: number
  kind: SignalKind | string
  market: string
  code: string
  kl_type: string
  type: string
  direction: SignalDirection | string
  time_key: string
  dedup_key: string
  /** 评级分（0~100；无评级为 null） */
  grade_score: number | null
  /** 信号私有字段（买卖点含 stop/target/entry_point/ladder，策略含 task_id 等） */
  payload: Record<string, unknown>
  source_ref: string
  status: SignalStatus | string
  backfilled: boolean
  first_seen_at: number | null
  last_seen_at: number | null
  closed_at: number | null
  /** 列表接口随行返回；详情接口返回全部周期 */
  outcomes?: SignalOutcome[]
  /** 详情接口附带的近期公告与新闻（旧后端可能缺省，读取时必须容错） */
  news?: NewsItem[]
}

/** 信号统计行（GET /api/signals/stats，Task 13b 使用） */
export interface SignalStatsRow {
  /** 分组键（group_by 维度取值：type/kind/code/…） */
  key: string
  total: number
  with_outcome: number
  /** T+1 平均收益率（百分点） */
  avg_return_pct: number | null
  /** T+1 胜率（0~1） */
  win_rate: number | null
  /** T+1 平均超额（百分点） */
  avg_excess_pct: number | null
}

/** 信号台账查询参数（page_size 后端上限 200） */
export interface SignalQuery {
  kind?: string
  type?: string
  code?: string
  kl_type?: string
  status?: string
  date_from?: string
  date_to?: string
  min_score?: number
  page?: number
  page_size?: number
}

/** 信号台账分页响应（后端字段为 items，不使用通用 PageRes.list） */
export interface SignalPageRes {
  items: SignalEvent[]
  total: number
  page: number
  page_size: number
}

/** 信号统计分组维度（GET /api/signals/stats，Task 13b） */
export type SignalStatsGroupBy = 'type' | 'kind' | 'kl_type' | 'grade'

/** 信号统计查询参数（kind/日期区间可选） */
export interface SignalStatsQuery {
  group_by?: SignalStatsGroupBy
  kind?: string
  date_from?: string
  date_to?: string
}

// ---------------------------------------------------------------------------
// 数据中心 / 新闻（GET /api/data/sources/health、GET /api/data/quotes、
// GET /api/news、POST /api/news/refresh，Phase 2）
// ---------------------------------------------------------------------------

/** 数据源健康行（GET /api/data/sources/health 列表项） */
export interface DataSourceHealth {
  provider: string
  api_name: string
  /** 最近成功时间（ms 时间戳；从未成功为 null） */
  last_success_at: number | null
  /** 最近失败时间（ms 时间戳；从未失败为 null） */
  last_failure_at: number | null
  consecutive_failures: number
  /** 平均耗时（ms；无样本为 null） */
  avg_latency_ms: number | null
  /** 熔断截止时间（ms 时间戳；未熔断为 null） */
  breaker_open_until: number | null
  last_error: string | null
}

/** 实时行情快照（GET /api/data/quotes 按 code 索引的值） */
export interface Quote {
  code: string
  name: string | null
  price: number | null
  pre_close: number | null
  open: number | null
  high: number | null
  low: number | null
  volume: number | null
  amount: number | null
  /** 涨跌幅（百分点，如 1.23 表示 +1.23%） */
  change_pct: number | null
  /** 命中数据的提供者 */
  provider: string | null
  /** 报价币种：CNY / HKD / USD（缺失时省略） */
  currency?: string
  /** 快照时间（ms 时间戳） */
  as_of: number | null
}

/** 行情字典：code → 快照 */
export type QuoteMap = Record<string, Quote>

/** 公告 / 新闻条目（GET /api/news 列表项；信号详情 news 字段同形） */
export interface NewsItem {
  id: number
  source: string
  code: string
  title: string
  url: string
  /** 发布时间（ms 时间戳；未知为 null） */
  published_at: number | null
  /** 摘要（后端可能为 NULL） */
  summary: string | null
}

/** 新闻查询参数（GET /api/news） */
export interface NewsQuery {
  code?: string
  source?: string
  date_from?: string
  date_to?: string
  limit?: number
}

/** 新闻采集请求体（POST /api/news/refresh；后端将 codes 截断到 10 个） */
export interface NewsRefreshBody {
  codes?: string[]
  /** 回溯天数 1~7（后端默认口径） */
  days?: number
}

/** 新闻采集结果（POST /api/news/refresh） */
export interface NewsRefreshResult {
  fetched: number
  inserted: number
  /** 采集失败的交易日（YYYY-MM-DD） */
  failed_dates: string[]
}

// ---------------------------------------------------------------------------
// 任务运行（GET /api/tasks、SSE event: task，Task 11）
// ---------------------------------------------------------------------------

/** 任务运行状态（task_run 状态机：queued → running → succeeded/failed；
 *  仅 queued 可被取消为 cancelled；skipped 为跳过） */
export type TaskRunStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'cancelled'
  | 'skipped'

/** 任务运行记录（GET /api/tasks 列表项 / SSE event: task 帧） */
export interface TaskRun {
  id: number
  kind: string
  status: TaskRunStatus | string
  /** 进度百分比（0~100，整数） */
  progress: number
  params: Record<string, unknown>
  error: string | null
  started_at: number | null
  ended_at: number | null
}

// ---------------------------------------------------------------------------
// 通知路由与投递（GET/PUT /api/notify 契约，任务权限 notify:manage，Task 13b）
// ---------------------------------------------------------------------------

/** 通知路由（notify_route 行；created_at 为 epoch 毫秒，未落库为 null） */
export interface NotifyRoute {
  event_type: string
  /** 渠道名列表（in_app/wecom_webhook/wecom_bot/feishu_webhook/dingtalk_webhook/email） */
  channels: string[]
  /** 最低角色：viewer / trader / admin */
  min_role: string
  enabled: boolean
  created_at: number | null
}

/** 新建/覆盖路由请求体（PUT /api/notify/routes/{event_type}） */
export interface NotifyRouteInput {
  channels: string[]
  min_role: string
  enabled: boolean
}

/** 渠道配置状态（GET /api/notify/channels） */
export interface NotifyChannel {
  name: string
  configured: boolean
}

/** 渠道测试结果（POST /api/notify/channels/{channel}/test） */
export interface NotifyChannelTestResult {
  ok: boolean
  error: string | null
  latency_ms: number
}

/** 投递日志行（notify_delivery；时间戳为 epoch 毫秒） */
export interface NotifyDelivery {
  id: number
  event_type: string | null
  event_key: string | null
  task_id: number | null
  channel: string | null
  target: string | null
  /** ok / failed / skipped */
  status: string
  attempts: number
  error: string | null
  latency_ms: number
  created_at: number | null
}

/** 投递日志查询参数（channel/status/limit 过滤） */
export interface NotifyDeliveryQuery {
  channel?: string
  status?: string
  limit?: number
}

// ---------------------------------------------------------------------------
// 预警（GET/POST /api/alerts 契约，Task 8/11）
// ---------------------------------------------------------------------------

/** 预警规则类型（对齐 WebAPI/alerts/indicators.RULE_TYPES） */
export type AlertRuleType =
  | 'price_above'
  | 'price_below'
  | 'price_cross_below'
  | 'price_cross_above'
  | 'pct_change'
  | 'volume_ratio'
  | 'ma_cross'
  | 'macd_cross'
  | 'rsi_threshold'
  | 'bsp_new'
  | 'pattern_new'
  | 'strategy_new'
  | 'monitor_pnl'

/** 规则参数（按 rule_type 取用；后端 params 为自由 JSON） */
export interface AlertRuleParams {
  /** price_above/price_below/price_cross_below/price_cross_above/pct_change/volume_ratio/rsi_threshold/monitor_pnl */
  threshold?: number
  /** ma_cross */
  fast?: number
  slow?: number
  /** rsi_threshold */
  period?: number
  above?: boolean
  /** bsp_new/pattern_new/strategy_new */
  types?: string[]
  min_score?: number
  [key: string]: unknown
}

/** 预警规则（alert_rule 行；时间戳为 epoch 毫秒或 null） */
export interface AlertRule {
  id: number
  name: string
  owner_user_id: number | null
  market: string
  /** 单只股票代码（多代码时为首个，兼容字段） */
  code: string
  /** 多股票代码列表（行情类规则至少 code/codes 之一非空） */
  codes: string[]
  stock_name: string
  kl_type: string
  rule_type: AlertRuleType | string
  params: AlertRuleParams
  /** 展示用中文条件（后端由 rule_type/params 派生） */
  condition: string
  enabled: boolean
  cooldown_minutes: number
  max_triggers_per_day: number
  trigger_count: number
  last_triggered_at: number | null
  created_at: number | null
}

/** 新建/更新规则请求体（owner_user_id 由后端强制/不可修改） */
export interface AlertRulePayload {
  name: string
  market?: string
  code?: string
  codes?: string[]
  kl_type?: string
  rule_type: AlertRuleType | string
  params?: AlertRuleParams
  enabled?: boolean
  cooldown_minutes?: number
  max_triggers_per_day?: number
}

/** 规则触发明细（GET /api/alerts/rules/{id}/triggers） */
export interface AlertTrigger {
  id: number
  rule_id: number
  code: string
  triggered_at: number | null
  snapshot: Record<string, unknown>
  message: string
  dedup_key: string
}

/** 站内通知（GET /api/alerts/notifications；read_at=null 表示未读） */
export interface AlertNotification {
  id: number
  user_id: number
  event_type: string
  title: string
  /** Markdown 正文，前端按纯文本展示 */
  body: string
  ref_type: string | null
  /** 后端列为 VARCHAR（写入时 str(ref_id)），按字符串返回 */
  ref_id: string | null
  read_at: number | null
  created_at: number | null
}

/** 规则试算结果（POST /api/alerts/rules/{id}/test） */
export interface AlertTestResult {
  triggered: boolean
  reason: string
  quote: Record<string, unknown> | null
}

// ---------------------------------------------------------------------------
// 系统管理
// ---------------------------------------------------------------------------
export interface User {
  id: number
  username: string
  nickname: string
  role: string
  role_name: string
  status: 'active' | 'disabled'
  created_at: number
}

export interface Role {
  id: number
  name: string
  code: string
  description: string
  user_count: number
  perms: string[]
  /** 内置 admin 角色：删除/权限修改受保护（design D2） */
  is_admin: boolean
}

export interface Permission {
  id: number
  code: string
  name: string
  category: string
}

// ---------------------------------------------------------------------------
// 大模型问答
// ---------------------------------------------------------------------------
export interface QaRecord {
  id: number
  question: string
  answer: string
  starred: boolean
  created_at: number
}

/** 系统提示词读写（GET/PUT /api/qa/system-prompt，按用户隔离，空值回退内置默认） */
export interface SystemPromptInfo {
  prompt: string
}

/** ask SSE 流式事件回调（design D8.2：delta / done / error 三事件） */
export interface QaStreamHandlers {
  /** LLM 增量文本 */
  onDelta: (text: string) => void
  /** 生成完成且落库成功，携带完整记录（可异步刷新列表） */
  onDone: (record: QaRecord) => void | Promise<void>
  /** 生成/落库失败（不产生残缺记录） */
  onError: (detail: string) => void
}

// ---------------------------------------------------------------------------
// LLM 供应商（design D8.1：cc-switch 式预设切换，manage 权限管理）
// ---------------------------------------------------------------------------
/** 供应商预设（api_key 已脱敏，仅尾 4 位明文） */
export interface LlmProvider {
  id: number
  name: string
  base_url: string
  api_key: string
  model: string
  active: boolean
}

/** 新增供应商请求体 */
export interface LlmProviderInput {
  name: string
  base_url: string
  api_key: string
  model: string
}

/** 更新供应商请求体（api_key 省略表示不修改） */
export interface LlmProviderUpdateInput {
  name: string
  base_url: string
  model: string
  api_key?: string
}

/** 测试连接结果 */
export interface LlmTestResult {
  ok: boolean
  detail: string
}

// ---------------------------------------------------------------------------
// LLM 用量与预算（Phase 3 Task 8：manage 权限查看）
// ---------------------------------------------------------------------------
/** 用量明细项；tokens/耗时/费用可能为 null（供应商未返回或未配置单价） */
export interface LlmUsageItem {
  id: number
  scene: string
  provider: string
  model: string
  prompt_tokens: number | null
  completion_tokens: number | null
  latency_ms: number | null
  cost: number | null
  /** 毫秒时间戳 */
  created_at: number | null
}

/** 按场景聚合 */
export interface LlmUsageSceneBucket {
  scene: string
  calls: number
  cost: number
  prompt_tokens: number
  completion_tokens: number
}

/** 按（供应商, 模型）聚合 */
export interface LlmUsageModelBucket {
  provider: string
  model: string
  calls: number
  cost: number
  prompt_tokens: number
  completion_tokens: number
}

/** 月度汇总（total_* 为数值，by_* 已按成本倒序） */
export interface LlmUsageSummary {
  total_cost: number
  total_calls: number
  by_scene: LlmUsageSceneBucket[]
  by_model: LlmUsageModelBucket[]
}

/** GET /system/llm/usage 响应 */
export interface LlmUsageResponse {
  month: string
  items: LlmUsageItem[]
  summary: LlmUsageSummary
}

/** GET /system/llm/usage/summary 响应 */
export interface LlmUsageSummaryResponse extends LlmUsageSummary {
  month: string
}

/** GET /system/llm/budget 响应（budget<=0 表示未配置/不限，exceeded 恒为 false） */
export interface LlmBudget {
  month: string
  cost: number
  budget: number
  exceeded: boolean
}

// ---------------------------------------------------------------------------
// 系统诊断（Phase 4 Task 4，GET /system/doctor，manage 权限）
// ---------------------------------------------------------------------------
export interface DoctorPgStatus {
  ok: boolean
  detail: string
}

export interface DoctorDuckdbStatus {
  ok: boolean
  latest_bar: string | null
  detail: string
}

export interface DoctorLlmStatus {
  configured: boolean
  provider: string
  model: string
  detail: string
}

export interface DoctorDataSource {
  provider: string
  api_name: string
  consecutive_failures: number
  breaker_open_until: number | null
  last_error: string | null
}

/** 数据源健康段：PG 不可达时 list_health 静默返回空，故需 ok/detail 区分空表与读不到 */
export interface DoctorDataSourcesStatus {
  ok: boolean
  detail: string
  items: DoctorDataSource[]
}

export interface DoctorNotifyChannel {
  name: string
  configured: boolean
}

export interface DoctorNotifyStatus {
  ok: boolean
  detail?: string
  channels: DoctorNotifyChannel[]
  routes_enabled: number
  recent_failed: number
}

export interface DoctorTasksStatus {
  ok: boolean
  detail?: string
  running: number
  recent_failed: number
}

export interface DoctorFeatures {
  portfolio: boolean
  review: boolean
  news: boolean
  screening: boolean
  alerts: boolean
}

/** GET /system/doctor 响应（各段独立降级，接口本身始终 200） */
export interface SystemDoctorReport {
  checked_at: number
  pg: DoctorPgStatus
  duckdb: DoctorDuckdbStatus
  llm: DoctorLlmStatus
  data_sources: DoctorDataSourcesStatus
  notify: DoctorNotifyStatus
  tasks: DoctorTasksStatus
  features?: DoctorFeatures
}

// ---------------------------------------------------------------------------
// 缠论参数配置（chan-config-panel）
// ---------------------------------------------------------------------------
/** 参数控件类型 */
export type ChanParamControl = 'bool' | 'integer' | 'number' | 'select' | 'multi' | 'preset'

/** 参数分组 id */
export type ChanParamGroup = 'bsp_judgement' | 'ladder_annotation' | 'structure'

/** 单个参数元数据（后端 `build_schema()` 的输出项） */
export interface ChanParamSchema {
  key: string
  label: string
  group: ChanParamGroup
  /** 组内子分类（如「一买判据」「T2 阶梯」），用于二级标题 */
  subtype: string
  control: ChanParamControl
  choices: Array<string | number> | null
  choice_labels: Record<string, string> | null
  min: number | null
  max: number | null
  step: number | null
  /** 是否允许填 inf（仅 `divergence_rate`） */
  allow_inf: boolean
  /** 受限取值的固定说明（行下方常驻显示） */
  caveat: string
  /** 条件项：仅在 `visible_when` 满足时显示 */
  conditional: boolean
  visible_when: Record<string, unknown> | null
  /** 历史参数：内核仍在算，但没有任何消费方（不进入接口/界面）。默认隐藏，
   *  抽屉底部的「显示历史参数」可临时展开 */
  legacy: boolean
  /** 这是什么（白话） */
  plain: string
  /** 改动会发生什么（白话）。说明卡标题按控件类型生成，不写死「调大调小」 */
  effect: string
  /** 影响哪些买卖点或结构（白话） */
  scope: string
  /** 内核默认值（已跟随当前档位） */
  default: unknown
  /** 枚举取值的逐项附加说明（`macd_algo` / `bsp1_new_extreme_mode` / `bsp1_trend_mode`）。
   *  行下方只显示**当前选中项**的说明；问号卡片按 `choices` 顺序列出**全部**选项的规则 */
  choice_caveats?: Record<string, string>
  /** 枚举取值的「是什么意思」说明（与 `choice_caveats` 的「有什么限制」区分）。
   *  只出现在问号卡片的「选项规则」清单里，不会落到行下方常驻警告行。 */
  choice_hints?: Record<string, string>
  /** 「选项规则」清单的排序维度（如「宽松 → 严格」「严格 → 宽松」）。缺省由前端兜底 */
  choice_order_hint?: string
  /** 计算公式（逐行字符串，等宽字体渲染）。仅带公式判据的参数（如 `max_bs2_rate`）填充；
   *  问号卡片在 plain 之后以「计算公式」区块展示 */
  formula?: string[]
}

/** 参数分组元信息 */
export interface ChanParamGroupMeta {
  id: ChanParamGroup
  title: string
  hint: string
  collapsed_by_default: boolean
  count: number
}

/** `GET /api/chan-config/schema` 响应 */
export interface ChanConfigSchema {
  groups: ChanParamGroupMeta[]
  params: ChanParamSchema[]
  presets: string[]
  counts: {
    total: number
    unconditional: number
    conditional: number
    /** 默认可见的常驻项（扣掉 legacy），抽屉标题的「N 项」用它 */
    unconditional_visible: number
    /** 历史参数个数（默认隐藏） */
    legacy: number
  }
  /**
   * 内核出厂默认（`CChanConfig()` 空构造反射），**不随用户配置漂移**。
   *
   * 与 `params[].default` 的区别：后者是「当前生效口径下该项的值」，用户改过
   * 配置后它会跟着变。判断「某项是否被用户显式覆盖过」必须用不漂移的基线，
   * 否则已保存的覆盖项会在下一次保存时被静默丢弃。
   *
   * 等价于 `preset_baselines.standard`（standard 的预设展开为空）。
   * 注意：判断覆盖基线要优先用 `preset_baselines[当前档位]`，见该字段说明。
   */
  kernel_defaults: Record<string, unknown>
  /**
   * 各档位**预设展开后**的默认值，如 `{ standard: {...}, legacy: {...} }`。
   *
   * 这是「恢复默认」与 overrides 比较的正确基线：legacy 档会把
   * `min_zs_cnt` / `bsp1_trend` / `macd_algo` 等十余项展开成不同取值，
   * 拿 `kernel_defaults` 当基线会把这些预设项误判成用户覆盖写进 overrides，
   * 从此不再跟随档位切换。缺失该档位时退回 `kernel_defaults`。
   */
  preset_baselines: Record<string, Record<string, unknown>>
}

/** `GET /api/chan-config` 响应 */
export interface ChanConfigState {
  /** 全部参数的生效值（键为参数 key） */
  effective: Record<string, unknown>
  /** 用户显式改过的项（生效语义的来源） */
  overrides: Record<string, unknown>
  preset: string
  version: number | null
  initialized: boolean
}

/** `PUT /api/chan-config` 请求体 */
export interface ChanConfigSaveInput {
  overrides: Record<string, unknown>
  preset: string
  full_snapshot?: Record<string, unknown>
}

/** `PUT /api/chan-config` 响应 */
export interface ChanConfigSaveResult {
  ok: boolean
  version: number
  overrides: Record<string, unknown>
  preset: string
}

/** 批量同步任务状态 */
export interface ChanSyncJob {
  job_id: number
  status: 'running' | 'interrupted' | 'done' | 'failed'
  total: number
  done: number
  failed: number
  summary: Record<string, unknown> | null
  started_at: string | null
  finished_at: string | null
  config_version: number | null
  current_version: number | null
}

/** `GET /api/chan-config/sync/status` 响应 */
export interface ChanSyncStatus {
  running: boolean
  job: ChanSyncJob | null
  /** 任务启动后配置又变了 → 结果不代表当前口径 */
  stale: boolean
}

// ---------------------------------------------------------------------------
// 组合（portfolio）
// ---------------------------------------------------------------------------

/** 组合账户 */
export interface PortfolioAccount {
  id: number
  name: string
  market: string
  base_currency: string
  initial_cash: number
  /** 创建时间（毫秒 epoch） */
  created_at: number | null
}

export type PortfolioSide = 'buy' | 'sell'

/** 成交流水 */
export interface PortfolioTrade {
  id: number
  account_id: number
  code: string
  side: PortfolioSide
  qty: number
  price: number
  fee: number
  /** 成交日 YYYY-MM-DD */
  traded_at: string
  signal_event_id: number | null
  note: string
  created_at: number | null
}

/** 新增成交请求体 */
export interface PortfolioTradeInput {
  code: string
  side: PortfolioSide
  qty: number
  price: number
  fee?: number
  traded_at: string
  note?: string
  /** 可选：关联信号事件，用于逐信号盈亏统计 */
  signal_event_id?: number | null
}

/** 资金流水（正入负出） */
export interface PortfolioCashEntry {
  id: number
  account_id: number
  amount: number
  occurred_at: string
  note: string
  created_at: number | null
}

/** 持仓估值行（无有效价格时 price/market_value/unrealized_pnl/pnl_pct 为 null） */
export interface PortfolioPosition {
  code: string
  name: string
  qty: number
  avg_cost: number
  price: number | null
  cost_value: number
  market_value: number | null
  unrealized_pnl: number | null
  /** 浮盈百分比（已是百分数单位，如 10 = 10%） */
  pnl_pct: number | null
  day_change_pct: number | null
  /** 持仓权重：market_value / Σ已定价持仓市值 × 100；无有效价格时为 null */
  weight: number | null
  /** 占总资产（含现金）百分比；total_assets 为 0 时可能为 null */
  asset_weight?: number | null
  price_source: 'quote' | 'close' | null
}

/** 账户汇总（金额元；百分比已是百分数单位） */
export interface PortfolioSummary {
  cash: number
  market_value: number
  total_assets: number
  total_pnl: number
  realized_pnl_total: number
  unrealized_pnl: number
  position_count: number
}

/** `GET /api/portfolio/accounts/{id}/positions` 响应 */
export interface PortfolioValuation {
  positions: PortfolioPosition[]
  summary: PortfolioSummary
}

/** CSV 导入错误（line 为物理行号，含表头） */
export interface PortfolioImportError {
  line: number
  message: string
}

/** `POST /api/portfolio/accounts/{id}/import` 响应 */
export interface PortfolioImportResult {
  /** 通过校验的行数 */
  valid: number
  errors: PortfolioImportError[]
  /** 实际写入行数（dry_run 或任一行失败时为 0） */
  imported: number
  dry_run: boolean
  /** true 表示同一 import_id 的重复请求，未写库 */
  duplicate?: boolean
}

/** 逐信号盈亏（GET /api/portfolio/accounts/{id}/signals） */
export interface PortfolioSignalPnl {
  signal_event_id: number
  codes: string[]
  buy_qty: number
  /** 买入成交额（qty*price，不含费） */
  buy_amount: number
  sell_qty: number
  /** 卖出成交额（qty*price，不含费） */
  sell_amount: number
  avg_buy_price: number | null
  net_qty: number
  realized_pnl: number | null
  unrealized_pnl: number | null
  market_value: number | null
  price: number | null
}

// ---------------------------------------------------------------------------
// 大盘复盘（GET /api/review/latest、GET /api/review、POST /api/review/generate，
// Phase 3）
// ---------------------------------------------------------------------------

/** 指数快照（payload.indices 项） */
export interface ReviewIndex {
  name: string
  price: number | null
  /** 涨跌幅（百分点，如 1.23 表示 +1.23%） */
  change_pct: number | null
}

/** 市场广度（payload.breadth；缺失字段一律按「无数据」处理） */
export interface ReviewBreadth {
  up?: number | null
  down?: number | null
  flat?: number | null
  limit_up?: number | null
  limit_down?: number | null
  total?: number | null
  /** 上涨占比（0–1，如 0.62 表示 62%） */
  up_ratio?: number | null
  /** 涨跌幅中位数（百分点） */
  median_change_pct?: number | null
  /** 成交额合计（元） */
  total_amount?: number | null
}

/** 涨停池项（payload.limit_pool，最多 10 条） */
export interface ReviewLimitItem {
  code: string
  name: string
  price: number | null
  change_pct: number | null
  /** 封单额（元；未知为 null） */
  seal_amount: number | null
  /** 连板数（未知为 null） */
  streak: number | null
  industry?: string
}

/** 板块排名项（payload.sectors.top/bottom） */
export interface ReviewSector {
  code?: string
  name: string
  change_pct: number | null
  /** 领涨股（可能为空） */
  leader?: string
}

/** 板块涨幅前 5 / 后 5 */
export interface ReviewSectors {
  top?: ReviewSector[]
  bottom?: ReviewSector[]
}

/** 复盘关联新闻（payload.news，最多 10 条） */
export interface ReviewNews {
  title: string
  url: string
  /** 发布时间（ms 时间戳；未知为 null） */
  published_at: number | null
  source?: string
  code?: string
}

/** 复盘 payload（后端 service.generate 组装） */
export interface ReviewPayload {
  trade_date?: string
  market?: string
  indices?: ReviewIndex[]
  breadth?: ReviewBreadth
  limit_pool?: ReviewLimitItem[]
  sectors?: ReviewSectors
  /** 兼容扁平字段（旧契约按 sectors_top/sectors_bottom 描述） */
  sectors_top?: ReviewSector[]
  sectors_bottom?: ReviewSector[]
  news?: ReviewNews[]
}

/** 复盘行（GET /api/review/latest 与 GET /api/review 列表项） */
export interface MarketReview {
  id: number
  trade_date: string
  market: string
  payload: ReviewPayload
  markdown: string
  llm_used: boolean
  /** 生成时间（ms 时间戳） */
  created_at: number | null
}

/** 复盘历史查询参数（GET /api/review） */
export interface ReviewListQuery {
  from?: string
  to?: string
  market?: string
  limit?: number
}

/** POST /api/review/generate 请求体 */
export interface ReviewGenerateBody {
  /** 只能省略或传今日；历史/未来日期后端返回 422 */
  date?: string
  /** 是否尝试大模型解读；省略由后端默认策略决定 */
  use_llm?: boolean
}

/** POST /api/review/generate 响应（不含 payload，需刷新列表获取正文） */
export interface ReviewGenerateResult {
  trade_date: string
  market: string
  markdown: string
  llm_used: boolean
  /** 至少一个通知渠道投递成功 */
  pushed: boolean
  /** 投递尝试次数 */
  attempted: number
}
