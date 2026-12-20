import client from '../client'
import type { BspRecord, BspAggregate, PageRes } from '@/api/types'

/** 买卖点查询参数 */
export interface BspQuery {
  page: number
  page_size: number
  keyword?: string
  bsp_type?: string
  direction?: 'buy' | 'sell' | ''
  kl_type?: string
  /** 日期范围起点（YYYY-MM-DD）；与 date_to 双端齐备按闭区间匹配，只传一端单边过滤，空则不过滤 */
  date_from?: string | null
  /** 日期范围终点（YYYY-MM-DD）；与 date_from 双端齐备按闭区间匹配，只传一端单边过滤，空则不过滤 */
  date_to?: string | null
  /** 确认状态过滤（bsp-sure-annotation D3，后端同风格三态字符串）：'confirmed' 只看已确认、'preview' 只看未确认、空=不过滤 */
  sure?: string
  /** 确认阶梯级别过滤（bsp-page-level-filter-and-batch-monitor D1）：'L1'/'L2'/'L3'/'L4'，空=不过滤。
   *  无「未定级」取值——存量行按 is_sure 兜底后必为 L4 或 L2。 */
  ladder?: string
  /** 证据强度定性档位（逗号分隔，多选）：'很强'/'较强'/'一般'/'偏弱'/'很弱' */
  grade_qual?: string
  /** 证据强度分下限（0~100） */
  grade_score_min?: number | null
  /** 证据强度分上限（0~100） */
  grade_score_max?: number | null
  /** 买卖点精确时间起点（YYYY-MM-DD HH:mm:ss） */
  time_from?: string | null
  /** 买卖点精确时间终点（YYYY-MM-DD HH:mm:ss） */
  time_to?: string | null
  /** 涨跌幅下限（%，支持小数与负数） */
  change_pct_min?: number | null
  /** 涨跌幅上限（%，支持小数与负数） */
  change_pct_max?: number | null
  /** 多条件组合排序，逗号分隔 field:asc|desc（如 grade_score:desc,change_pct:desc,bsp_time:desc） */
  sort?: string
}

/** 买卖点列表（服务端分页） */
export function getBspList(query: BspQuery) {
  return client.get<unknown, PageRes<BspRecord>>('/bsp', { params: query })
}

/** 按时间取价响应（design D12） */
export interface PriceAtResult {
  price: number
  time_key: string
}

/** 取该股票指定周期上不晚于 time 的最近一根 K 线收盘价（design D12，监控弹窗价格联动） */
export function getPriceAt(code: string, klType: string, time: string) {
  return client.get<unknown, PriceAtResult>('/bsp/price-at', {
    params: { code, kl_type: klType, time },
  })
}

/** 板块聚合 */
export function getBspAggregate() {
  return client.get<unknown, BspAggregate[]>('/bsp/aggregate')
}

/** 最近 N 个 A 股交易日响应 */
export interface RecentTradingDaysResult {
  days: string[]
  date_from: string
  date_to: string
  time_from: string
  time_to: string
  source: string
}

/** 获取最近 N 个 A 股交易日及对应时间范围（优先 PG/麦蕊交易日历，回退 exchange_calendars XSHG） */
export function getRecentTradingDays(days = 2) {
  return client.get<unknown, RecentTradingDaysResult>('/bsp/trading-days', {
    params: { days },
  })
}

/**
 * bsp_index 原始行（bsp-page-change 4.2：GET /api/bsp/{code} 返回）
 * 字段对齐后端 get_bsp_by_code：bsp_date 为 ISO 日期字符串（YYYY-MM-DD），
 * bsp_type 为 CEnum.BSP_TYPE.value 原始值（'1'/'2'/'2s'/'3a'/'3b'/'1p'），
 * 与 BspRecord（bsp_date ms 时间戳、标签化 bsp_type）不同，调用方需做映射。
 * is_sure（bsp-sure-annotation 3.3）：确认状态，口径与 BspRecord.is_sure 一致。
 */
export interface BspIndexRow {
  code: string
  kl_type: string
  autype: string
  bsp_date: string
  bsp_type: string
  is_buy: boolean
  price: number
  time_key: string
  is_sure: boolean
  /** 确认阶梯级别（bsp-ladder-change）：'L1'/'L2'/'L3'/'L4'，NULL 行后端按 is_sure 兜底映射 */
  ladder?: string | null
  /** 介入点候选命中（chan-entry-point-candidate 4.3）：bsp_index 三列透传 */
  entry_point?: boolean
  entry_method?: string | null
  entry_level?: number | null
}

/** 指定股票的多级别买卖点（区间套），kl_types 过滤周期集合 */
export function getBspByCode(code: string, klTypes?: string[]) {
  const params: { kl_types?: string } = {}
  if (klTypes && klTypes.length > 0) {
    params.kl_types = klTypes.join(',')
  }
  return client.get<unknown, BspIndexRow[]>(`/bsp/${encodeURIComponent(code)}`, { params })
}
