import { http, HttpResponse, delay } from 'msw'
import {
  alertRules,
  alertNotifications,
  addRule,
  updateRule,
  removeRule,
  setRuleEnabled,
  testRuleMock,
  listTriggersMock,
  markRead,
  markAllRead,
} from '../data/alerts'

export const alertsHandlers = [
  http.get('/api/alerts/rules', async () => {
    await delay(200)
    return HttpResponse.json(alertRules)
  }),

  http.post('/api/alerts/rules', async ({ request }) => {
    await delay(200)
    const body = await request.json() as Parameters<typeof addRule>[0]
    return HttpResponse.json(addRule(body))
  }),

  http.put('/api/alerts/rules/:id', async ({ params, request }) => {
    await delay(200)
    const body = await request.json() as Partial<Parameters<typeof updateRule>[1]>
    const rule = updateRule(Number(params.id), body)
    return rule
      ? HttpResponse.json(rule)
      : HttpResponse.json({ detail: '规则不存在' }, { status: 404 })
  }),

  http.delete('/api/alerts/rules/:id', async ({ params }) => {
    await delay(200)
    removeRule(Number(params.id))
    return HttpResponse.json({ success: true })
  }),

  http.post('/api/alerts/rules/:id/enable', async ({ params }) => {
    await delay(100)
    return HttpResponse.json(setRuleEnabled(Number(params.id), true))
  }),

  http.post('/api/alerts/rules/:id/disable', async ({ params }) => {
    await delay(100)
    return HttpResponse.json(setRuleEnabled(Number(params.id), false))
  }),

  http.post('/api/alerts/rules/:id/test', async ({ params }) => {
    await delay(200)
    return HttpResponse.json(testRuleMock(Number(params.id)))
  }),

  http.get('/api/alerts/rules/:id/triggers', async ({ params }) => {
    await delay(150)
    return HttpResponse.json(listTriggersMock(Number(params.id)))
  }),

  http.get('/api/alerts/notifications', async ({ request }) => {
    await delay(200)
    const url = new URL(request.url)
    const unreadOnly = url.searchParams.get('unread_only') === 'true'
    const items = unreadOnly
      ? alertNotifications.filter((n) => n.read_at == null)
      : alertNotifications
    return HttpResponse.json(items)
  }),

  http.post('/api/alerts/notifications/:id/read', async ({ params }) => {
    await delay(100)
    markRead(Number(params.id))
    return HttpResponse.json({ success: true })
  }),

  http.post('/api/alerts/notifications/read-all', async () => {
    await delay(100)
    markAllRead()
    return HttpResponse.json({ success: true, updated: alertNotifications.length })
  }),
]
