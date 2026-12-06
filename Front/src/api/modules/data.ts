import client from '../client'
import type { DataSourceHealth, Quote, QuoteMap } from '@/api/types'

/**
 * 数据中心 API（WebAPI/routers/data.py，权限 menu:data）。
 * - 健康表无 PG 时返回空列表
 * - 复位熔断需 manage 权限；无 PG/不可达 503，行不存在 404
 * - 行情预览单次最多 200 个代码（超出后端 422）
 */

/** 全部数据源健康行（含熔断截止时间） */
export function getHealth() {
  return client.get<unknown, DataSourceHealth[]>('/data/sources/health')
}

/** 复位指定数据源的熔断与连续失败计数（管理员/管理权限） */
export function resetBreaker(provider: string, apiName: string) {
  return client.post<unknown, { success: boolean }>(
    `/data/sources/${encodeURIComponent(provider)}/${encodeURIComponent(apiName)}/reset-breaker`,
  )
}

/** 已上线后端的行情包装形态（与文档化的扁平字典并存，归一化后对页面透明） */
interface QuotesEnvelope {
  quotes?: Record<string, Partial<Quote>>
  provider?: string | null
}

/**
 * 实时行情预览，返回按 code 索引的扁平字典。
 *
 * 文档契约为扁平字典；为兼容现有 `{quotes, provider}` 包装响应，
 * 这里统一归一化：缺失的 code/provider 由请求键与外层 provider 补齐。
 */
export async function getQuotes(codes: string[]): Promise<QuoteMap> {
  const res = await client.get<unknown, QuoteMap | QuotesEnvelope>('/data/quotes', {
    params: { codes: codes.join(',') },
  })

  const envelope = res as QuotesEnvelope
  const wrapped = envelope?.quotes
  if (wrapped && typeof wrapped === 'object') {
    const provider = envelope.provider ?? null
    const out: QuoteMap = {}
    for (const [code, raw] of Object.entries(wrapped)) {
      const quote = (raw || {}) as Partial<Quote>
      out[code] = {
        code: quote.code || code,
        name: quote.name ?? null,
        price: quote.price ?? null,
        pre_close: quote.pre_close ?? null,
        open: quote.open ?? null,
        high: quote.high ?? null,
        low: quote.low ?? null,
        volume: quote.volume ?? null,
        amount: quote.amount ?? null,
        change_pct: quote.change_pct ?? null,
        provider: quote.provider ?? provider,
        as_of: quote.as_of ?? null,
      }
    }
    return out
  }

  // 扁平文档形态：补全可能省略的 code，避免页面按数组渲染时丢键
  const out: QuoteMap = {}
  for (const [code, raw] of Object.entries((res || {}) as QuoteMap)) {
    const quote = (raw || {}) as Quote
    out[code] = { ...quote, code: quote.code || code }
  }
  return out
}
