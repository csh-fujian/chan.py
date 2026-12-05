import client from '../client'
import type {
  NotifyChannel,
  NotifyChannelTestResult,
  NotifyDelivery,
  NotifyDeliveryQuery,
  NotifyRoute,
  NotifyRouteInput,
} from '@/api/types'

/**
 * 通知路由 API（WebAPI/routers/notify.py，权限 notify:manage）。
 * - 路由表/渠道状态/投递日志：无 PG 时后端返回空集合，不报错
 * - 写路由：无 PG 时 503「数据库未配置」，错误文案由 client 拦截器展示
 */

/** 全部事件类型的通知路由 */
export function getRoutes() {
  return client.get<unknown, NotifyRoute[]>('/notify/routes')
}

/** 新建或覆盖一条路由（未知事件类型/渠道 → 422，非法 min_role → 422） */
export function updateRoute(eventType: string, payload: NotifyRouteInput) {
  return client.put<unknown, NotifyRoute>(
    `/notify/routes/${encodeURIComponent(eventType)}`,
    payload,
  )
}

/** 渠道名与配置状态（只看环境变量/运行时实例，不发网络请求） */
export function getChannels() {
  return client.get<unknown, NotifyChannel[]>('/notify/channels')
}

/** 向指定渠道发送测试消息（admin 之外的渠道读全局配置，站内/企微私聊发本人） */
export function testChannel(channel: string) {
  return client.post<unknown, NotifyChannelTestResult>(
    `/notify/channels/${encodeURIComponent(channel)}/test`,
  )
}

/** 投递日志（channel/status 过滤，最新在前，limit 默认 100） */
export function getDeliveries(params: NotifyDeliveryQuery = {}) {
  return client.get<unknown, NotifyDelivery[]>('/notify/deliveries', { params })
}
