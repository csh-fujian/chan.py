import client from '../client'
import type { SignalEvent, SignalPageRes, SignalQuery } from '@/api/types'

/**
 * 信号中心 API（WebAPI/routers/signals.py，权限 menu:signals）。
 * - 台账分页：每项随行附带 outcomes（列表只含已评估周期）
 * - 单条详情：返回全部周期结果；不存在 404
 * - 关闭信号：幂等；无 PG 时 503
 */

/** 信号台账分页查询（page_size 后端上限 200） */
export function getSignals(params: SignalQuery = {}) {
  return client.get<unknown, SignalPageRes>('/signals', { params })
}

/** 单条信号 + 全部周期结果 */
export function getSignal(id: number) {
  return client.get<unknown, SignalEvent>(`/signals/${id}`)
}

/** 关闭信号（已关闭再关闭按成功处理） */
export function closeSignal(id: number) {
  return client.post<unknown, { success: boolean }>(`/signals/${id}/close`)
}
