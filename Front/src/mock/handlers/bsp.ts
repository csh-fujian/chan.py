import { http, HttpResponse, delay } from 'msw'
import { bspRecords, getBspAggregate, getBspByCode as mockByCode, ENTRY_PSEUDO_FAMILIES } from '../data/bsp'
import { rawTypeOf } from '@/utils/bsp'

/** 本地时区 YYYY-MM-DD（与查询表单 date_from/date_to 参数对齐） */
function localDateStr(ts: number): string {
  const d = new Date(ts)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

/** 本地时区 YYYY-MM-DD HH:mm:ss（与查询表单 time_from/time_to 参数对齐） */
function localDateTimeStr(ts: number): string {
  const d = new Date(ts)
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  const ss = String(d.getSeconds()).padStart(2, '0')
  return `${localDateStr(ts)} ${hh}:${mm}:${ss}`
}

function parseOptionalNumber(raw: string | null): number | null {
  if (raw === null || raw.trim() === '') return null
  const n = Number(raw)
  return Number.isFinite(n) ? n : null
}

function parseSortSpecs(raw: string): Array<{ field: string; dir: 'asc' | 'desc' }> {
  const out: Array<{ field: string; dir: 'asc' | 'desc' }> = []
  const seen = new Set<string>()
  for (const part of raw.split(',')) {
    const token = part.trim()
    if (!token) continue
    const [fRaw, dRaw] = token.includes(':') ? token.split(':', 2) : [token, token === 'code' ? 'asc' : 'desc']
    const field = fRaw.trim()
    const dir = dRaw.trim().toLowerCase() === 'asc' ? 'asc' : 'desc'
    if (seen.has(field)) continue
    seen.add(field)
    out.push({ field, dir })
  }
  return out
}

export const bspHandlers = [
  http.get('/api/bsp', async ({ request }) => {
    await delay(300)
    const url = new URL(request.url)
    const page = Number(url.searchParams.get('page') || '1')
    const pageSize = Number(url.searchParams.get('page_size') || '20')
    const keyword = url.searchParams.get('keyword') || ''
    const bspType = url.searchParams.get('bsp_type') || ''
    const direction = url.searchParams.get('direction') || ''
    // 周期条件（design D1/D5）：30m/60m/D/W/M，空串 = 不过滤
    const klType = url.searchParams.get('kl_type') || ''
    // 日期范围条件（D7）：双端齐备按闭区间（YYYY-MM-DD 字符串比较），单端单边，双空不过滤
    const dateFrom = url.searchParams.get('date_from') || ''
    const dateTo = url.searchParams.get('date_to') || ''
    const timeFrom = url.searchParams.get('time_from') || ''
    const timeTo = url.searchParams.get('time_to') || ''
    // 确认状态过滤（bsp-sure-annotation D3/D4）：confirmed 只回 true、preview 只回 false、缺省不过滤
    const sure = url.searchParams.get('sure') || ''
    // 级别过滤（bsp-page-level-filter-and-batch-monitor D1）：L1/L2/L3/L4，空串 = 不过滤。
    const ladder = url.searchParams.get('ladder') || ''
    // 证据强度与涨跌幅过滤
    const gradeQualRaw = url.searchParams.get('grade_qual') || ''
    const gradeQuals = gradeQualRaw.split(',').map((s) => s.trim()).filter(Boolean)
    const gradeScoreMin = parseOptionalNumber(url.searchParams.get('grade_score_min'))
    const gradeScoreMax = parseOptionalNumber(url.searchParams.get('grade_score_max'))
    const changePctMin = parseOptionalNumber(url.searchParams.get('change_pct_min'))
    const changePctMax = parseOptionalNumber(url.searchParams.get('change_pct_max'))
    const sortSpecs = parseSortSpecs(url.searchParams.get('sort') || '')

    let list = bspRecords.slice()
    if (keyword) list = list.filter((r) => r.code.includes(keyword) || r.name.includes(keyword))
    if (bspType) {
      const family = ENTRY_PSEUDO_FAMILIES[bspType]
      if (family) {
        list = family.length > 0
          ? list.filter((r) => r.entry_point === true && family.includes(rawTypeOf(r.bsp_type)))
          : list.filter((r) => r.entry_point === true)
      } else {
        list = list.filter((r) => r.bsp_type === bspType)
      }
    }
    if (direction) list = list.filter((r) => r.direction === direction)
    // 与后端 query_bsp(exclude_minor=True) 同口径：未指定周期时默认不展示 5m/15m
    if (klType) list = list.filter((r) => r.kl_type === klType)
    else list = list.filter((r) => r.kl_type !== '5m' && r.kl_type !== '15m')
    if (ladder) list = list.filter((r) => r.ladder === ladder)
    if (sure === 'confirmed') list = list.filter((r) => r.is_sure === true)
    else if (sure === 'preview') list = list.filter((r) => r.is_sure === false)
    if (gradeQuals.length > 0) {
      list = list.filter((r) => !!r.grade && gradeQuals.includes(r.grade.grade))
    }
    if (gradeScoreMin !== null) {
      list = list.filter((r) => !!r.grade && r.grade.score >= gradeScoreMin)
    }
    if (gradeScoreMax !== null) {
      list = list.filter((r) => !!r.grade && r.grade.score <= gradeScoreMax)
    }
    if (changePctMin !== null) {
      list = list.filter((r) => r.change_pct >= changePctMin)
    }
    if (changePctMax !== null) {
      list = list.filter((r) => r.change_pct <= changePctMax)
    }
    if (dateFrom || dateTo) {
      list = list.filter((r) => {
        const d = localDateStr(r.bsp_date)
        if (dateFrom && d < dateFrom) return false
        if (dateTo && d > dateTo) return false
        return true
      })
    }
    if (timeFrom || timeTo) {
      list = list.filter((r) => {
        const dt = localDateTimeStr(r.bsp_date)
        if (timeFrom && dt < timeFrom) return false
        if (timeTo && dt > timeTo) return false
        return true
      })
    }

    if (sortSpecs.length > 0) {
      list.sort((a, b) => {
        for (const { field, dir } of sortSpecs) {
          const mul = dir === 'asc' ? 1 : -1
          if (field === 'grade_score') {
            const av = a.grade?.score ?? null
            const bv = b.grade?.score ?? null
            if (av === null && bv === null) continue
            if (av === null) return 1
            if (bv === null) return -1
            if (av !== bv) return (av - bv) * mul
          } else if (field === 'bsp_time') {
            if (a.bsp_date !== b.bsp_date) return (a.bsp_date - b.bsp_date) * mul
          } else if (field === 'change_pct') {
            if (a.change_pct !== b.change_pct) return (a.change_pct - b.change_pct) * mul
          } else if (field === 'current_price') {
            if (a.current_price !== b.current_price) return (a.current_price - b.current_price) * mul
          } else if (field === 'bsp_price') {
            if (a.bsp_price !== b.bsp_price) return (a.bsp_price - b.bsp_price) * mul
          } else if (field === 'code') {
            const cmp = a.code.localeCompare(b.code)
            if (cmp !== 0) return cmp * mul
          }
        }
        return b.bsp_date - a.bsp_date
      })
    }

    const total = list.length
    const start = (page - 1) * pageSize
    const pageList = list.slice(start, start + pageSize)
    return HttpResponse.json({ list: pageList, total, page, page_size: pageSize })
  }),

  http.get('/api/bsp/aggregate', async () => {
    await delay(200)
    return HttpResponse.json(getBspAggregate())
  }),

  http.get('/api/bsp/trading-days', async ({ request }) => {
    await delay(100)
    const url = new URL(request.url)
    const rawDays = Number(url.searchParams.get('days') || '2')
    const days = Number.isFinite(rawDays) ? Math.min(30, Math.max(1, Math.trunc(rawDays))) : 2
    const picked: string[] = []
    let cur = new Date()
    while (picked.length < days) {
      if (cur.getDay() !== 0 && cur.getDay() !== 6) {
        picked.push(localDateStr(cur.getTime()))
      }
      cur = new Date(cur.getFullYear(), cur.getMonth(), cur.getDate() - 1)
    }
    picked.reverse()
    const dateFrom = picked[0]
    const dateTo = picked[picked.length - 1]
    return HttpResponse.json({
      days: picked,
      date_from: dateFrom,
      date_to: dateTo,
      time_from: `${dateFrom} 00:00:00`,
      time_to: `${dateTo} 23:59:59`,
      source: 'mock_weekday',
    })
  }),

  // 多级别买卖点（区间套，bsp-page-change 4.2）：kl_types 逗号分隔过滤，未传=全部周期。
  // 注意在 /api/bsp/:code 之前已注册具体路径，顺序不影响（aggregate 是静态段，优先匹配）
  http.get('/api/bsp/:code', async ({ params, request }) => {
    await delay(250)
    const code = String(params.code || '')
    const klTypesParam = new URL(request.url).searchParams.get('kl_types') || ''
    const klTypes = klTypesParam
      ? klTypesParam.split(',').map((t) => t.trim()).filter(Boolean)
      : undefined
    return HttpResponse.json(mockByCode(code, klTypes))
  }),
]
