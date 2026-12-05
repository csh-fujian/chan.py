import client from '../client'
import type { PageRes } from '@/api/types'

/**
 * 形态信号 API（chan-pattern-buy-signal 任务 5.1）。
 * 后端 routers/pattern.py；文案（name/cautions/scoring）由后端按当前口径现算返回。
 */

/** 形态类型键（对齐 WebAPI/pattern_meta.PATTERN_META）：买向 8 + 卖向 13 */
export type PatternType =
  | 'w_bottom'
  | 'head_shoulders'
  | 'box_breakout'
  | 'ascending_triangle'
  | 'low_flag'
  | 'v_reversal'
  | 'rounding_bottom'
  | 'cup_handle'
  // 顶部看跌形态（chan-pattern-sell-signal）
  | 'dark_cloud_cover'
  | 'shooting_star'
  | 'hanging_man'
  | 'high_engulfing'
  | 'high_engulfing_gap'
  // 十二种顶部逃顶形态扩展（2026-11-29，新增 8 种）
  | 'double_top'
  | 'triple_top'
  | 'head_shoulders_top'
  | 'rounding_top'
  | 'box_top'
  | 'bearish_harami'
  | 'deluge'
  | 'counter_attack'
  | 'evening_star'

/** 信号方向：buy=底部形态 / sell=顶部形态 */
export type PatternDirection = 'buy' | 'sell'

/** 形态信号行（GET /api/pattern 返回） */
export interface PatternRecord {
  code: string
  kl_type: string
  autype: string
  pattern_type: PatternType
  /** 现算中文名（如「W底（双重底）」） */
  name: string
  /** 注意事项（弹窗展示，后端现算） */
  cautions: string[]
  /** 评分项文案（三轴，弹窗展示） */
  scoring: {
    struct?: { item: string; weight: number }[]
    vol?: { item: string; weight: number }[]
    confirm?: { item: string; weight: number }[]
    position?: { item: string; weight: number }[]
  }
  /** 信号方向（sell-signal）：buy=底部形态 / sell=顶部形态 */
  direction: PatternDirection
  pattern_date: string
  confirm_time_key: string
  price: number | null
  ref_line_high: number | null
  ref_line_low: number | null
  /** 置信分 0~100；null = 未评估的存量行（前端显示「未评估」，不猜分） */
  score: number | null
  qual: string | null
  invalid: boolean
  /** 一票否决原因键；veto_text 为现算白话 */
  veto: string | null
  veto_text: string | null
  detail: {
    key_points?: { role: string; idx: number; price: number }[]
    volume_ratio?: number
    retest?: boolean
    predict?: PatternPredictPayload
  }
  /** 预测三态（后端从 detail.predict 上提）；null/缺省 = 该信号无预测点 */
  predict?: PatternPredictPayload | null
  /**
   * 确认状态（2026-11-29 pending 行放行落库后新增）：false = 未确认、仅有
   * 预测点的行，confirm_time_key/price 报的是预测 K 线锚定值；缺省/true =
   * 已确认形态（存量行全部是确认行）。
   */
  confirmed?: boolean
}

/** 预测三态载荷（与 serializer._predict_payload 同构） */
export interface PatternPredictPayload {
  pre_idx: number
  pre_time: string
  pre_price: number
  /** 预测目标位（竖向虚线的终点）：结构类=颈线下沿 / 蜡烛类=形态日最低价 */
  pre_ref_price?: number
  pre_score: number
  pre_qual: string
  outcome: 'pending' | 'confirmed' | 'failed'
  outcome_idx: number | null
  outcome_time: string | null
  evidence: Record<string, unknown>
  /**
   * 圆弧底分档预测点（2026-11-29 用户方案：C 点张角 30° / 60° 各触发一次）。
   * 主预测点 pre_* 恒等于首个成立档；缺省/空数组 = 单预测点形态（旧行为）。
   */
  tiers?: PatternPredictTier[]
}

/** 分档预测点（每档独立的预测 K 线、分数与三态） */
export interface PatternPredictTier {
  /** 档位角度（30 / 60） */
  tier: number
  pre_idx: number
  pre_time: string
  pre_price: number
  pre_score: number
  pre_qual: string
  outcome: 'pending' | 'confirmed' | 'failed'
  outcome_idx: number | null
  outcome_time: string | null
  evidence: Record<string, unknown>
}

/** 形态查询参数 */
export interface PatternQuery {
  page: number
  page_size: number
  pattern_type?: string
  kl_type?: string
  date_from?: string | null
  date_to?: string | null
  code?: string
  keyword?: string
  /** 失效状态三态：'' 全部 / 'true' 仅失效 / 'false' 仅有效 */
  invalid?: string
  score_min?: number | null
  /** 方向过滤（sell-signal）：'' 全部 / 'buy' 买向 / 'sell' 卖向；
   *  sell 且未传 code 时后端默认只返回关注范围（自选 ∪ 监控）信号 */
  direction?: string
  /** 预测状态过滤：'' 全部 / 'any' 有预测 / 'pending' / 'confirmed' / 'failed' */
  predict?: string
}

/** 分页查询形态信号 */
export function getPatternList(query: PatternQuery) {
  return client.get<unknown, PageRes<PatternRecord>>('/pattern', { params: query })
}

/** 形态元数据（GET /api/pattern/meta） */
export interface PatternMetaItem {
  name: string
  brief: string
  confirm_desc: string
  cautions: string[]
  /** 市场逻辑（逐条白话；tooltip 解释「为什么这个形态意味着什么」） */
  market_logic: string[]
  /** 方向：买向键无该字段（默认 buy），卖向键为 'sell' */
  direction?: 'buy' | 'sell'
  scoring: {
    struct: { item: string; weight: number }[]
    vol: { item: string; weight: number }[]
    /** 买向为 confirm 轴；卖向为 position 轴（可能缺失） */
    confirm?: { item: string; weight: number }[]
    position?: { item: string; weight: number }[]
  }
}

export function getPatternMeta() {
  return client.get<unknown, { patterns: Record<string, PatternMetaItem>; veto_text: Record<string, string> }>(
    '/pattern/meta',
  )
}

/** 形态类型清单（筛选下拉）——带 direction 供前端按买/卖分组（sell-signal 任务 3.3） */
export interface PatternTypeItem {
  value: PatternType
  label: string
  brief: string
  direction?: 'buy' | 'sell'
}

export function getPatternTypes() {
  return client.get<unknown, PatternTypeItem[]>('/pattern/types')
}

/** K 线页 overlay 数据（/api/klines 响应的 pattern[] 字段） */
export interface KlinePatternItem {
  type: PatternType
  /** 信号方向：buy=底部形态 / sell=顶部形态（sell-signal 任务 3.3） */
  direction: 'buy' | 'sell'

  name: string
  confirm_idx: number
  confirm_time: string
  /**
   * 确认状态（2026-11-29 pending 行放行上图后新增）：false = 未确认的
   * pending 预测行 —— confirm_idx/confirm_time 此时报的是**预测 K 线**
   * （锚点兜底），不画确认标签、只画预测标签，弹窗走预测浮窗口径。
   */
  confirmed: boolean
  price: number
  ref_line_high: number
  ref_line_low: number
  key_points: { role: string; idx: number; price: number }[]
  struct_begin_idx: number
  struct_end_idx: number
  score: number
  qual: string
  invalid: boolean
  veto: string | null
  volume_ratio: number
  /** MACD 背离附加分证据（2026-11-28：形态 + 背离共振加分，无背离时缺省） */
  divergence?: {
    /** top=顶背离（卖向） / bottom=底背离（买向） */
    type: 'top' | 'bottom'
    /** 背离程度强度 0.2~1.0（轻度/中度/重度） */
    strength: number
    /** 实际加到分数上的分值（强度 × 20 封顶） */
    bonus: number
    /** 附加分上限（常量 20，展示用） */
    max: number
  } | null
  /**
   * 形态预测三态（XXX-预，2026-11-29）：在突破之前给出的试仓预判。
   * null = 本形态没有可用预测点，前端不绘制预测标识（不猜候选）。
   */
  predict?: {
    /** 预测 K 线下标（首次满足两族判据那根） */
    pre_idx: number
    pre_time: string
    pre_price: number
    /** 预测目标位（竖向虚线的终点）：结构类=颈线下沿 / 蜡烛类=形态日最低价 */
    pre_ref_price?: number
    /** 预测可信度 0~100（天然低于确认分，天然 ≤95） */
    pre_score: number
    pre_qual: string
    /** pending=预测中 / confirmed=已确认 / failed=预测失败 */
    outcome: 'pending' | 'confirmed' | 'failed'
    outcome_idx: number | null
    outcome_time: string | null
    /** 两族判据的量化证据（段量柱求和、缩量比、承接比、MACD 求和） */
    evidence: Record<string, unknown>
    /**
     * 圆弧底分档预测点（2026-11-29 用户方案：C 点张角 30° / 60° 各触发一次）。
     * 主预测点（本对象其余字段）恒等于首个成立档；缺省 = 单预测点形态。
     */
    tiers?: Array<{
      /** 档位角度（30 / 60） */
      tier: number
      pre_idx: number
      pre_time: string
      pre_price: number
      pre_score: number
      pre_qual: string
      outcome: 'pending' | 'confirmed' | 'failed'
      outcome_idx: number | null
      outcome_time: string | null
      evidence: Record<string, unknown>
    }>
  } | null
  /** 确认时间在最近 M 根（M=5）内且未失效 → 图表醒目提示 */
  is_new: boolean
  cautions: string[]
}
