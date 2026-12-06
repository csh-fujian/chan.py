<template>
  <div class="page-layout">
    <div class="main-panel">
      <div class="data-page">
        <!-- ================= 1. 数据源健康 ================= -->
        <section class="panel reveal reveal--1">
          <div class="panel__head">
            数据源健康
            <span class="panel__sub">连续失败与熔断由数据源管理器自动记录</span>
            <span class="spacer"></span>
            <el-input
              v-model="ingestCodesInput"
              size="small"
              placeholder="代码（可选，默认全部）"
              clearable
              class="ingest-codes-input"
              :disabled="ingestLoading"
            />
            <button
              class="btn btn--primary btn--sm"
              :disabled="!canIngest || ingestLoading"
              :title="canIngest ? '仅灌数据库中已有日线的股票' : '需要数据中心权限（menu:data）'"
              @click="onManualIngest"
            >
              手动灌数
            </button>
            <button class="btn btn--default btn--sm" :disabled="healthLoading" @click="loadHealth">
              <el-icon><Refresh /></el-icon> 刷新
            </button>
          </div>
          <div class="tbl-wrap" v-loading="healthLoading">
            <el-table
              :data="healthRows"
              :row-key="healthKey"
              empty-text="暂无数据源健康记录"
              style="width: 100%"
            >
              <el-table-column label="数据源 / 接口" min-width="200">
                <template #default="{ row }">
                  <div class="cell-src">
                    <span class="mono cell-src__provider">{{ row.provider || '—' }}</span>
                    <span class="cell-src__api">{{ row.api_name || '—' }}</span>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="连续失败" width="90" align="center">
                <template #default="{ row }">
                  <span
                    class="badge"
                    :class="row.consecutive_failures > 0 ? 'badge--rise' : 'badge--disabled'"
                  >
                    {{ row.consecutive_failures ?? 0 }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="平均耗时" width="100" align="right">
                <template #default="{ row }">
                  <span class="num">{{ fmtMs(row.avg_latency_ms) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="熔断至" width="180">
                <template #default="{ row }">
                  <span class="num" :class="{ 'is-cooling': isBreakerOpen(row) }">
                    {{ fmtBreaker(row.breaker_open_until) }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="最后错误" min-width="220">
                <template #default="{ row }">
                  <el-tooltip
                    v-if="row.last_error"
                    :content="row.last_error"
                    placement="top"
                    :show-after="200"
                  >
                    <span class="error-text">{{ truncate(row.last_error, 42) }}</span>
                  </el-tooltip>
                  <span v-else class="dim">—</span>
                </template>
              </el-table-column>
              <el-table-column v-if="canManage" label="操作" width="90" align="right">
                <template #default="{ row }">
                  <el-button
                    link
                    type="primary"
                    size="small"
                    :loading="resettingKey === healthKey(row)"
                    @click="onResetBreaker(row)"
                  >
                    复位
                  </el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
          <div v-if="ingestResult" class="ingest-result">
            <span class="ingest-result__ok">
              灌数任务{{ ingestResult.taskId != null ? ` #${ingestResult.taskId}` : '' }} 已提交
            </span>
            <span class="dim">在任务中心查看进度</span>
          </div>
        </section>

        <!-- ================= 2. 行情预览 ================= -->
        <section class="panel reveal reveal--2">
          <div class="panel__head">
            行情预览
            <span class="panel__sub">逗号分隔，最多 {{ MAX_QUOTE_CODES }} 个代码</span>
            <span class="spacer"></span>
            <el-input
              v-model="codesInput"
              size="small"
              placeholder="sz.000001,sh.600000"
              clearable
              class="codes-input"
              @keyup.enter="onQueryQuotes"
            />
            <button class="btn btn--primary btn--sm" :disabled="quotesLoading" @click="onQueryQuotes">
              查询
            </button>
          </div>
          <div class="tbl-wrap" v-loading="quotesLoading">
            <el-table
              :data="quoteRows"
              row-key="code"
              empty-text="输入股票代码后查询实时行情"
              style="width: 100%"
            >
              <el-table-column label="代码" width="140">
                <template #default="{ row }">
                  <span class="mono">{{ row.code }}</span>
                </template>
              </el-table-column>
              <el-table-column label="名称" min-width="130">
                <template #default="{ row }">
                  <span>{{ row.name || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="现价" width="110" align="right">
                <template #default="{ row }">
                  <span class="num">{{ fmtPrice(row.price) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="涨跌幅" width="110" align="right">
                <template #default="{ row }">
                  <span class="num" :class="pctClass(row.change_pct)">
                    {{ fmtPct(row.change_pct) }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="提供者" width="120">
                <template #default="{ row }">
                  <span>{{ row.provider || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="快照时间" width="150">
                <template #default="{ row }">
                  <span class="num dim">{{ fmtDateTime(row.as_of) }}</span>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </section>

        <!-- ================= 3. 公告与新闻 ================= -->
        <section class="panel reveal reveal--3">
          <div class="panel__head">
            公告与新闻
            <span class="panel__sub">采集最近 1~7 天公告；可选代码最多 10 个</span>
            <span class="spacer"></span>
            <el-select v-model="newsDays" size="small" class="news-days" :disabled="newsRefreshing">
              <el-option v-for="d in DAY_OPTIONS" :key="d" :label="`近 ${d} 天`" :value="d" />
            </el-select>
            <el-input
              v-model="newsCodesInput"
              size="small"
              placeholder="代码（可选）"
              clearable
              class="news-codes-input"
              :disabled="newsRefreshing"
            />
            <span class="news-hint" :class="{ 'is-warn-text': newsCodesOverflow }">
              {{ newsCodesHint }}
            </span>
            <button
              class="btn btn--primary btn--sm"
              :disabled="!canRefreshNews || newsRefreshing"
              :title="canRefreshNews ? '' : '需要数据中心权限（menu:data）'"
              @click="onRefreshNews"
            >
              <el-icon><Refresh /></el-icon> 采集新闻
            </button>
          </div>
          <div class="panel__body news-body">
            <div
              v-if="newsResult"
              class="news-result"
              :class="newsFailedDates.length ? 'is-warn' : 'is-ok'"
            >
              <span>
                抓取 {{ newsResult.fetched ?? 0 }} 条，新增 {{ newsResult.inserted ?? 0 }} 条
              </span>
              <span v-if="newsFailedDates.length" class="news-result__failed">
                失败交易日：{{ newsFailedDates.join('、') }}
              </span>
              <span v-else class="dim">无失败交易日</span>
            </div>
            <p v-else class="news-hint">
              点击「采集新闻」按最近 {{ newsDays }} 天抓取公告，采集结果会关联股票代码并出现在信号详情中。
            </p>
          </div>
        </section>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Refresh } from '@element-plus/icons-vue'
import { useAuthStore } from '@/stores/auth'
import * as dataApi from '@/api/modules/data'
import * as newsApi from '@/api/modules/news'
import type { DataSourceHealth, NewsRefreshResult, Quote, QuoteMap } from '@/api/types'

/**
 * 数据中心（Phase 2 Task 8 / Phase 4 Task 2，权限 menu:data）。
 * - 数据源健康：连续失败 / 平均耗时 / 熔断截止 / 最后错误，可复位熔断
 * - 手动灌数：触发 kl_ingest 任务（仅已有日线的股票），进度去任务中心看
 * - 行情预览：按代码查询实时快照
 * - 公告与新闻：按天数与可选代码触发采集
 */

const auth = useAuthStore()
/** 复位熔断需 manage；新闻采集/手动灌数需 menu:data；菜单可见性由路由 meta.perm 控制 */
const canManage = computed(() => auth.hasPerm('manage'))
const canRefreshNews = computed(() => auth.hasPerm('menu:data'))
const canIngest = computed(() => auth.hasPerm('menu:data'))

const MAX_QUOTE_CODES = 200
const QUOTE_DEFAULT = 'sz.000001,sh.600000'
const DAY_OPTIONS = [1, 2, 3, 4, 5, 6, 7]
const MAX_NEWS_CODES = 10

/** 解析逗号/空白（含中文逗号）分隔的代码，保序去重 */
function parseCodes(text: string): string[] {
  const seen = new Set<string>()
  const out: string[] = []
  for (const part of (text || '').split(/[,，\s]+/)) {
    const code = part.trim()
    if (!code || seen.has(code)) continue
    seen.add(code)
    out.push(code)
  }
  return out
}

// ---- 数据源健康 ----
const healthRows = ref<DataSourceHealth[]>([])
const healthLoading = ref(false)
const resettingKey = ref('')

function healthKey(row: DataSourceHealth): string {
  return `${row.provider}/${row.api_name}`
}

async function loadHealth() {
  healthLoading.value = true
  try {
    healthRows.value = (await dataApi.getHealth()) || []
  } catch {
    // 错误提示由 client 拦截器按后端 detail 展示
    healthRows.value = []
  } finally {
    healthLoading.value = false
  }
}

async function onResetBreaker(row: DataSourceHealth) {
  try {
    await ElMessageBox.confirm(
      `确定复位「${row.provider} / ${row.api_name}」的熔断状态？将清零连续失败并清空最后错误。`,
      '复位熔断',
      {
        type: 'warning',
        confirmButtonText: '复位',
        cancelButtonText: '取消',
      },
    )
  } catch {
    return
  }
  resettingKey.value = healthKey(row)
  try {
    await dataApi.resetBreaker(row.provider, row.api_name)
    ElMessage.success('熔断状态已复位')
    await loadHealth()
  } catch {
    // 无 PG 503 / 行不存在 404 的提示由拦截器展示
  } finally {
    resettingKey.value = ''
  }
}

// ---- 手动灌数 ----
const ingestCodesInput = ref('')
const ingestLoading = ref(false)
const ingestResult = ref<{ taskId: number | null } | null>(null)

async function onManualIngest() {
  if (!canIngest.value) return
  const codes = parseCodes(ingestCodesInput.value)
  const scope = codes.length ? `${codes.length} 个代码` : '全部股票'
  try {
    await ElMessageBox.confirm(
      `确定对${scope}手动灌数？仅数据库中已有日线（K_DAY/QFQ）的股票会被灌入。`,
      '手动灌数',
      {
        type: 'warning',
        confirmButtonText: '开始灌数',
        cancelButtonText: '取消',
      },
    )
  } catch {
    return
  }
  ingestLoading.value = true
  try {
    const res = await dataApi.ingestData(codes)
    ingestResult.value = { taskId: res?.task_run_id ?? null }
    ElMessage.success('灌数任务已提交，在任务中心查看进度')
  } catch {
    // 503（无 PG/DuckDB）、422（未知代码）、409（已有任务）由拦截器展示
    ingestResult.value = null
  } finally {
    ingestLoading.value = false
  }
}

// ---- 行情预览 ----
const codesInput = ref(QUOTE_DEFAULT)
const quotes = ref<QuoteMap>({})
const quoteOrder = ref<string[]>([])
const quotesLoading = ref(false)

const quoteRows = computed<Quote[]>(() =>
  quoteOrder.value.map((code) => quotes.value[code]).filter((q): q is Quote => !!q),
)

async function onQueryQuotes() {
  const codes = parseCodes(codesInput.value)
  if (!codes.length) {
    ElMessage.warning('请输入股票代码，如 sz.000001')
    return
  }
  if (codes.length > MAX_QUOTE_CODES) {
    ElMessage.warning(`单次最多查询 ${MAX_QUOTE_CODES} 个代码`)
    return
  }
  quotesLoading.value = true
  try {
    quotes.value = await dataApi.getQuotes(codes)
    quoteOrder.value = codes
  } catch {
    quotes.value = {}
    quoteOrder.value = []
  } finally {
    quotesLoading.value = false
  }
}

// ---- 公告与新闻 ----
const newsDays = ref(3)
const newsCodesInput = ref('')
const newsRefreshing = ref(false)
const newsResult = ref<NewsRefreshResult | null>(null)

const newsCodes = computed(() => parseCodes(newsCodesInput.value))
const newsFailedDates = computed(() => newsResult.value?.failed_dates || [])
const newsCodesOverflow = computed(() => newsCodes.value.length > MAX_NEWS_CODES)
const newsCodesHint = computed(() => {
  const count = newsCodes.value.length
  if (!count) return '代码可选'
  return newsCodesOverflow.value
    ? `已填 ${count}/${MAX_NEWS_CODES}，仅提交前 ${MAX_NEWS_CODES} 个`
    : `已填 ${count}/${MAX_NEWS_CODES}`
})

async function onRefreshNews() {
  if (!canRefreshNews.value) return
  const codes = newsCodes.value.slice(0, MAX_NEWS_CODES)
  newsRefreshing.value = true
  try {
    newsResult.value = await newsApi.refreshNews({
      codes: codes.length ? codes : undefined,
      days: newsDays.value,
    })
    ElMessage.success('新闻采集完成')
  } catch {
    // 失败提示由拦截器展示；清掉旧结果避免误读
    newsResult.value = null
  } finally {
    newsRefreshing.value = false
  }
}

// ---- 展示辅助 ----
function isBreakerOpen(row: DataSourceHealth): boolean {
  return row.breaker_open_until != null && row.breaker_open_until > Date.now()
}

/** 熔断时间：未熔断为 —；仍生效时标注「冷却中」；已到期展示本地时间 */
function fmtBreaker(ts: number | null): string {
  if (ts == null) return '—'
  return ts > Date.now() ? `冷却中 · ${fmtDateTime(ts)}` : fmtDateTime(ts)
}

function fmtDateTime(ts: number | null): string {
  if (ts == null) return '—'
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function fmtMs(value: number | null): string {
  return value == null ? '—' : `${value} ms`
}

function fmtPrice(value: number | null): string {
  return value == null ? '—' : value.toFixed(2)
}

function fmtPct(value: number | null): string {
  if (value == null) return '—'
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`
}

function pctClass(value: number | null): string {
  if (value == null || value === 0) return ''
  return value > 0 ? 'text-rise' : 'text-fall'
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…` : text
}

onMounted(() => {
  loadHealth()
  onQueryQuotes()
})
</script>

<style scoped>
.data-page {
  display: flex;
  flex-direction: column;
  gap: var(--sp-lg);
  flex: 1;
  min-width: 0;
}

.codes-input {
  width: 280px;
}
.ingest-codes-input {
  width: 200px;
}
.news-days {
  width: 100px;
}
.news-codes-input {
  width: 180px;
}

.cell-src {
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}
.cell-src__provider {
  color: var(--text-primary);
  font-weight: 600;
}
.cell-src__api {
  color: var(--text-disabled);
  font-size: 11px;
}

.is-cooling {
  color: var(--warning);
}

.error-text {
  font-size: 12px;
  color: var(--rise);
  cursor: help;
}

.ingest-result {
  display: flex;
  align-items: center;
  gap: var(--sp-md);
  padding: var(--sp-sm) var(--sp-lg);
  font-size: 12px;
  border-top: 1px solid var(--border-base);
}
.ingest-result__ok {
  color: var(--fall);
}

.news-hint {
  font-size: 12px;
  color: var(--text-disabled);
  white-space: nowrap;
}
.news-hint.is-warn-text {
  color: var(--warning);
}

.news-body {
  padding: var(--sp-md) var(--sp-lg);
}

.news-result {
  display: flex;
  align-items: center;
  gap: var(--sp-lg);
  font-size: 12px;
  line-height: 1.6;
  border-radius: var(--r-md);
  padding: var(--sp-sm) var(--sp-md);
  border: 1px solid transparent;
}
.news-result.is-ok {
  color: var(--fall);
  background: var(--fall-dim);
  border-color: var(--fall);
}
.news-result.is-warn {
  color: var(--warning);
  background: var(--warning-dim);
  border-color: var(--warning);
}
.news-result__failed {
  color: var(--rise);
}

.dim {
  color: var(--text-disabled);
}
</style>
