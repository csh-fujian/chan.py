import client from '../client'
import type { NewsItem, NewsQuery, NewsRefreshBody, NewsRefreshResult } from '@/api/types'

/**
 * 公告 / 新闻 API（WebAPI/routers/news.py）。
 * - 查询：登录即可；代码/来源/日期区间/条数均可选
 * - 采集：需 menu:data；后端会把 codes 截断到 10 个
 */

/** 新闻列表（按发布时间倒序，具体排序由后端决定） */
export function getNews(params: NewsQuery = {}) {
  return client.get<unknown, NewsItem[]>('/news', { params })
}

/** 触发新闻采集，返回抓取/入库条数与失败交易日（多源逐日抓取，可能超过默认 60s） */
export function refreshNews(body: NewsRefreshBody = {}) {
  return client.post<unknown, NewsRefreshResult>('/news/refresh', body, {
    timeout: 180000,
  })
}
