import client from '../client'
import type {
  AlertNotification,
  AlertRule,
  AlertRulePayload,
  AlertTestResult,
  AlertTrigger,
} from '@/api/types'

/**
 * 预警中心 API（WebAPI/routers/alerts.py，读 menu:alerts / 写 alert:manage）。
 * 归属：非管理员只能看到/修改自己的规则；时间戳为 epoch 毫秒或 null。
 */

/** 规则列表（非管理员只返回自己的规则） */
export function getRules() {
  return client.get<unknown, AlertRule[]>('/alerts/rules')
}

/** 新建规则（归属强制为当前用户） */
export function createRule(payload: AlertRulePayload) {
  return client.post<unknown, AlertRule>('/alerts/rules', payload)
}

/** 更新规则（owner_user_id 不可修改） */
export function updateRule(id: number, patch: Partial<AlertRulePayload>) {
  return client.put<unknown, AlertRule>(`/alerts/rules/${id}`, patch)
}

/** 删除规则 */
export function deleteRule(id: number) {
  return client.delete<unknown, { success: boolean }>(`/alerts/rules/${id}`)
}

/** 启用规则 */
export function enableRule(id: number) {
  return client.post<unknown, AlertRule>(`/alerts/rules/${id}/enable`)
}

/** 停用规则 */
export function disableRule(id: number) {
  return client.post<unknown, AlertRule>(`/alerts/rules/${id}/disable`)
}

/** 用实时行情试算一次（不写触发记录、不发通知） */
export function testRule(id: number) {
  return client.post<unknown, AlertTestResult>(`/alerts/rules/${id}/test`)
}

/** 规则的触发明细（最新在前，默认 50 条） */
export function getTriggers(id: number, limit = 50) {
  return client.get<unknown, AlertTrigger[]>(`/alerts/rules/${id}/triggers`, {
    params: { limit },
  })
}

/** 当前用户的站内通知 */
export function getNotifications(unreadOnly = false, limit = 100) {
  return client.get<unknown, AlertNotification[]>('/alerts/notifications', {
    params: { unread_only: unreadOnly, limit },
  })
}

/** 标记单条已读 */
export function markRead(id: number) {
  return client.post<unknown, { success: boolean }>(
    `/alerts/notifications/${id}/read`,
  )
}

/** 全部标为已读 */
export function markAllRead() {
  return client.post<unknown, { success: boolean; updated: number }>(
    '/alerts/notifications/read-all',
  )
}
