import client from '../client'
import type {
  ScreenerPromoteBody,
  ScreenerPromoteResult,
  ScreenerRun,
  ScreenerRunDetail,
  ScreenerRunRef,
  ScreenerStrategy,
} from '@/api/types'

/** 内置策略列表（key/name/description/params_schema/defaults） */
export function getStrategies() {
  return client.get<unknown, ScreenerStrategy[]>('/screener/strategies')
}

/** 新建运行并提交后台任务（返回 run_id，前端立即轮询详情） */
export function createRun(body: {
  strategy_key: string
  params?: Record<string, unknown>
  universe?: string
}) {
  return client.post<unknown, ScreenerRunRef>('/screener/runs', body)
}

/** 最近运行列表（created_at DESC, id DESC） */
export function getRuns(limit = 20) {
  return client.get<unknown, ScreenerRun[]>('/screener/runs', { params: { limit } })
}

/** 运行详情 + 结果明细（评分降序） */
export function getRun(id: number) {
  return client.get<unknown, ScreenerRunDetail>(`/screener/runs/${id}`)
}

/** 一键加入自选/监控（codes 缺省 = 该运行全部结果；幂等计数） */
export function promoteRun(id: number, body: ScreenerPromoteBody) {
  return client.post<unknown, ScreenerPromoteResult>(`/screener/runs/${id}/promote`, body)
}
