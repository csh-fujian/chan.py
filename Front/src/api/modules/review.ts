import client from '../client'
import type {
  MarketReview,
  ReviewGenerateBody,
  ReviewGenerateResult,
  ReviewListQuery,
} from '@/api/types'

/**
 * 大盘复盘 API（WebAPI/routers/review.py，权限 menu:review）。
 * - 最新/历史均为 200；无 PG 时 latest 404、列表返回空数组
 * - 生成是同步接口（含数据抓取、可选 LLM 与推送），可能耗时数秒
 */

/** 最新一篇复盘；无数据时后端返回 404 */
export function getLatest(market = 'cn') {
  return client.get<unknown, MarketReview>('/review/latest', { params: { market } })
}

/** 复盘历史（交易日倒序；limit 由后端夹取到 1~500） */
export function listReviews(params: ReviewListQuery = {}) {
  return client.get<unknown, MarketReview[]>('/review', {
    params: {
      from: params.from || undefined,
      to: params.to || undefined,
      market: params.market || 'cn',
      limit: params.limit,
    },
  })
}

/** 同步生成复盘（含推送）；LLM 开启时耗时更长，单独放宽超时 */
export function generateReview(body: ReviewGenerateBody = {}) {
  return client.post<unknown, ReviewGenerateResult>('/review/generate', body, {
    timeout: 180000,
  })
}
