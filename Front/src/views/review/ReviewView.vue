<template>
  <div class="page-layout">
    <div class="main-panel review-page">
      <!-- 工具栏：日期选择 / 生成 -->
      <div class="toolbar reveal reveal--1">
        <span class="toolbar__label">交易日</span>
        <el-select
          v-model="selectedDate"
          placeholder="最新交易日（今天）"
          style="width: 180px"
          :disabled="loading || !history.length"
          @change="onDateChange"
        >
          <el-option label="最新交易日（今天）" value="" />
          <el-option
            v-for="row in history"
            :key="row.trade_date"
            :label="dateLabel(row)"
            :value="row.trade_date"
          />
        </el-select>
        <span class="toolbar__hint">不选日期 = 生成最新交易日（今天）</span>
        <span
          v-if="current"
          class="badge"
          :class="current.llm_used ? 'badge--accent' : 'badge--default'"
        >
          {{ current.llm_used ? 'AI 解读' : '模板生成' }}
        </span>
        <span v-if="current" class="toolbar__meta">
          生成于 {{ fmtDateTime(current.created_at) }}
        </span>
        <span class="spacer"></span>
        <el-checkbox v-model="useLlm" :disabled="generating" class="llm-check">
          AI 解读
        </el-checkbox>
        <button class="btn btn--default btn--sm" :disabled="loading || generating" @click="refreshAll()">
          <el-icon><Refresh /></el-icon> 刷新
        </button>
        <button
          class="btn btn--primary btn--sm"
          :disabled="generating || !canGenerate"
          :title="canGenerate ? '' : '需要大盘复盘权限（menu:review）'"
          @click="onGenerate"
        >
          <el-icon><MagicStick /></el-icon>
          {{ generating ? '生成中…' : '生成复盘' }}
        </button>
      </div>

      <!-- 空态 / 加载 -->
      <div v-if="!current" class="panel empty-panel reveal reveal--2" v-loading="loading">
        <EmptyState :description="emptyText" />
      </div>

      <template v-else>
        <!-- 指数卡片 -->
        <div v-if="indices.length" class="index-grid reveal reveal--2">
          <div v-for="(item, index) in indices" :key="`${item.name}-${index}`" class="panel index-card">
            <div class="index-card__name">{{ item.name || '未命名指数' }}</div>
            <div class="index-card__price mono">{{ fmtPrice(item.price) }}</div>
            <div class="index-card__change">
              <ChangeBadge v-if="item.change_pct != null" :value="item.change_pct" />
              <span v-else class="dim">—</span>
            </div>
          </div>
        </div>
        <div v-else class="panel reveal reveal--2">
          <p class="empty-text">暂无指数数据</p>
        </div>

        <!-- 市场广度 -->
        <Panel title="市场广度" :sub="breadthSub" class="reveal reveal--3">
          <div class="breadth">
            <div v-if="breadthTotal > 0" class="breadth-bar">
              <span
                class="breadth-bar__seg breadth-bar__seg--up"
                :style="{ width: breadthSegments.up }"
              ></span>
              <span
                class="breadth-bar__seg breadth-bar__seg--flat"
                :style="{ width: breadthSegments.flat }"
              ></span>
              <span
                class="breadth-bar__seg breadth-bar__seg--down"
                :style="{ width: breadthSegments.down }"
              ></span>
            </div>
            <div class="breadth-legend">
              <span><i class="legend-dot legend-dot--up"></i>上涨 <b class="mono">{{ fmtCount(breadth.up) }}</b></span>
              <span><i class="legend-dot legend-dot--flat"></i>平盘 <b class="mono">{{ fmtCount(breadth.flat) }}</b></span>
              <span><i class="legend-dot legend-dot--down"></i>下跌 <b class="mono">{{ fmtCount(breadth.down) }}</b></span>
            </div>
            <div class="breadth-stats">
              <div class="breadth-stat">
                <span class="breadth-stat__label">涨停</span>
                <span class="breadth-stat__value mono text-rise">{{ fmtCount(breadth.limit_up) }}</span>
              </div>
              <div class="breadth-stat">
                <span class="breadth-stat__label">跌停</span>
                <span class="breadth-stat__value mono text-fall">{{ fmtCount(breadth.limit_down) }}</span>
              </div>
              <div class="breadth-stat">
                <span class="breadth-stat__label">成交额</span>
                <span class="breadth-stat__value mono">{{ fmtYi(breadth.total_amount) }}</span>
              </div>
              <div class="breadth-stat">
                <span class="breadth-stat__label">上涨占比</span>
                <span class="breadth-stat__value mono">{{ fmtRatio(breadth.up_ratio) }}</span>
              </div>
              <div class="breadth-stat">
                <span class="breadth-stat__label">涨跌中位数</span>
                <span class="breadth-stat__value mono">{{ fmtPct(breadth.median_change_pct) }}</span>
              </div>
            </div>
          </div>
        </Panel>

        <!-- 涨停池 -->
        <Panel
          title="涨停池"
          :sub="limitPool.length ? `${limitPool.length} 只` : ''"
          flush
          class="reveal reveal--3"
        >
          <el-table
            :data="limitRows"
            row-key="__key"
            empty-text="暂无涨停池数据"
            style="width: 100%"
          >
            <el-table-column label="代码" width="120">
              <template #default="{ row }">
                <span class="mono">{{ row.code || '—' }}</span>
              </template>
            </el-table-column>
            <el-table-column label="名称" min-width="120">
              <template #default="{ row }">
                <span>{{ row.name || '—' }}</span>
              </template>
            </el-table-column>
            <el-table-column label="现价" width="100" align="right">
              <template #default="{ row }">
                <span class="mono">{{ fmtPrice(row.price) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="涨跌幅" width="110" align="right">
              <template #default="{ row }">
                <ChangeBadge v-if="row.change_pct != null" :value="row.change_pct" />
                <span v-else class="dim">—</span>
              </template>
            </el-table-column>
            <el-table-column label="封单额" width="120" align="right">
              <template #default="{ row }">
                <span class="mono">{{ fmtYi(row.seal_amount) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="连板" width="90" align="center">
              <template #default="{ row }">
                <span class="mono">{{ fmtStreak(row.streak) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="行业" min-width="120">
              <template #default="{ row }">
                <span>{{ row.industry || '—' }}</span>
              </template>
            </el-table-column>
          </el-table>
        </Panel>

        <!-- 板块前五 / 后五 -->
        <div class="sector-grid reveal reveal--3">
          <Panel title="领涨板块" sub="涨幅前 5" flush>
            <el-table
              :data="sectorsTopRows"
              row-key="__key"
              empty-text="暂无板块数据"
              style="width: 100%"
            >
              <el-table-column label="板块" min-width="130">
                <template #default="{ row }">
                  <span>{{ row.name || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="涨跌幅" width="110" align="right">
                <template #default="{ row }">
                  <ChangeBadge v-if="row.change_pct != null" :value="row.change_pct" />
                  <span v-else class="dim">—</span>
                </template>
              </el-table-column>
              <el-table-column label="领涨股" min-width="120">
                <template #default="{ row }">
                  <span>{{ row.leader || '—' }}</span>
                </template>
              </el-table-column>
            </el-table>
          </Panel>

          <Panel title="领跌板块" sub="跌幅前 5" flush>
            <el-table
              :data="sectorsBottomRows"
              row-key="__key"
              empty-text="暂无板块数据"
              style="width: 100%"
            >
              <el-table-column label="板块" min-width="130">
                <template #default="{ row }">
                  <span>{{ row.name || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="涨跌幅" width="110" align="right">
                <template #default="{ row }">
                  <ChangeBadge v-if="row.change_pct != null" :value="row.change_pct" />
                  <span v-else class="dim">—</span>
                </template>
              </el-table-column>
              <el-table-column label="领涨股" min-width="120">
                <template #default="{ row }">
                  <span>{{ row.leader || '—' }}</span>
                </template>
              </el-table-column>
            </el-table>
          </Panel>
        </div>

        <!-- 相关新闻 -->
        <Panel title="相关新闻" :sub="news.length ? `${news.length} 条` : ''" class="reveal reveal--4">
          <ul v-if="news.length" class="news-list">
            <li v-for="(item, index) in news" :key="`${item.url || 'news'}-${index}`" class="news-item">
              <a
                v-if="safeNewsUrl(item.url)"
                :href="safeNewsUrl(item.url)"
                class="news-title"
                target="_blank"
                rel="noopener noreferrer"
              >
                {{ item.title || '（无标题）' }}
              </a>
              <span v-else class="news-title">{{ item.title || '（无标题）' }}</span>
              <div class="news-meta">
                <span v-if="item.source">{{ item.source }}</span>
                <span v-if="item.code" class="mono">{{ item.code }}</span>
                <span class="dim">{{ fmtDateTime(item.published_at) }}</span>
              </div>
            </li>
          </ul>
          <p v-else class="empty-text">暂无相关新闻</p>
        </Panel>

        <!-- 复盘正文（纯文本渲染，禁用 HTML） -->
        <Panel title="复盘正文" class="reveal reveal--5" flush>
          <pre class="review-md">{{ current.markdown || '暂无复盘正文' }}</pre>
        </Panel>
      </template>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { MagicStick, Refresh } from '@element-plus/icons-vue'
import Panel from '@/components/ui/Panel.vue'
import ChangeBadge from '@/components/ui/ChangeBadge.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { useAuthStore } from '@/stores/auth'
import { safeNewsUrl } from '@/utils/url'
import { generateReview, listReviews } from '@/api/modules/review'
import type {
  MarketReview,
  ReviewBreadth,
  ReviewPayload,
  ReviewSector,
} from '@/api/types'

/**
 * 大盘复盘（Phase 3）。
 * - 数据：GET /api/review（交易日倒序，含 payload/markdown），首行即最新
 * - 生成：POST /api/review/generate（同步、可能耗时数秒），成功后刷新
 * - 正文以纯文本 + pre-wrap 展示，绝不使用 v-html
 */

const MARKET = 'cn'
const HISTORY_LIMIT = 60

const auth = useAuthStore()
const canGenerate = computed(() => auth.hasPerm('menu:review'))

const current = ref<MarketReview | null>(null)
const history = ref<MarketReview[]>([])
const selectedDate = ref('')
const loading = ref(true)
const generating = ref(false)
const useLlm = ref(true)

const payload = computed<ReviewPayload>(() => current.value?.payload ?? {})
const indices = computed(() => payload.value.indices ?? [])
const breadth = computed<ReviewBreadth>(() => payload.value.breadth ?? {})
const limitPool = computed(() => payload.value.limit_pool ?? [])
const sectorsTop = computed<ReviewSector[]>(
  () => payload.value.sectors?.top ?? payload.value.sectors_top ?? [],
)
const sectorsBottom = computed<ReviewSector[]>(
  () => payload.value.sectors?.bottom ?? payload.value.sectors_bottom ?? [],
)
const news = computed(() => payload.value.news ?? [])

/**
 * 为表格行生成稳定唯一 key。Element Plus 的 row-key 回调只接收 row、不传
 * index，因此把 code → name → 下标 的兜底结果预先算进 __key。
 */
function withRowKeys<T extends object>(
  rows: T[],
  keyOf: (row: T) => string | number | null | undefined,
): (T & { __key: string })[] {
  return rows.map((row, index) => {
    const key = keyOf(row)
    return {
      ...row,
      __key: key != null && key !== '' ? String(key) : String(index),
    }
  })
}

const limitRows = computed(() =>
  withRowKeys(limitPool.value, (row) => row.code || row.name),
)
const sectorsTopRows = computed(() =>
  withRowKeys(sectorsTop.value, (row) => row.code || row.name),
)
const sectorsBottomRows = computed(() =>
  withRowKeys(sectorsBottom.value, (row) => row.code || row.name),
)

const emptyText = computed(() =>
  loading.value ? '加载中…' : '暂无复盘数据，点击右上角「生成复盘」开始',
)

const breadthSub = computed(() => {
  const total = breadth.value.total
  return total != null ? `共 ${fmtCount(total)} 只` : ''
})

/** 广度总数：优先 total，缺失时用涨/跌/平求和；为 0 时不画比例条 */
const breadthTotal = computed(() => {
  const total = toNum(breadth.value.total)
  if (total != null && total > 0) return total
  return (
    (toNum(breadth.value.up) ?? 0) +
    (toNum(breadth.value.down) ?? 0) +
    (toNum(breadth.value.flat) ?? 0)
  )
})

const breadthSegments = computed(() => {
  const total = breadthTotal.value
  const width = (value: number | null | undefined) => {
    const n = toNum(value) ?? 0
    if (total <= 0) return '0%'
    return `${((n / total) * 100).toFixed(2)}%`
  }
  return {
    up: width(breadth.value.up),
    flat: width(breadth.value.flat),
    down: width(breadth.value.down),
  }
})

// ---- 数据加载 ----
async function refreshAll(preferredDate = '') {
  loading.value = true
  try {
    const rows = await listReviews({ market: MARKET, limit: HISTORY_LIMIT })
    history.value = rows

    if (preferredDate) {
      // 生成完成后定位到后端返回的交易日；极端情况下不在列表则回退最新
      const target = rows.find((row) => row.trade_date === preferredDate)
      selectedDate.value = target ? preferredDate : ''
      current.value = target || rows[0] || null
      return
    }

    if (!selectedDate.value) {
      // 空值 = 最新交易日，始终展示列表首行
      current.value = rows[0] || null
      return
    }

    const selected = rows.find((row) => row.trade_date === selectedDate.value)
    if (selected) {
      current.value = selected
    } else {
      selectedDate.value = ''
      current.value = rows[0] || null
    }
  } catch {
    // 失败已由拦截器提示；首次失败时显示空态，已有内容保持不变
    if (!current.value) history.value = []
  } finally {
    loading.value = false
  }
}

/** 历史下拉切换：空值代表最新交易日；列表行已含完整 payload，无需额外请求 */
function onDateChange(date: string) {
  if (!date) {
    current.value = history.value[0] || null
    return
  }
  const row = history.value.find((item) => item.trade_date === date)
  if (row) current.value = row
}

// ---- 生成 ----
async function onGenerate() {
  const date = selectedDate.value || undefined
  const target = date ? `交易日 ${date}` : '最新交易日（今天）'
  try {
    await ElMessageBox.confirm(
      `将生成${target}的大盘复盘并推送通知，是否继续？`,
      '生成复盘',
      { confirmButtonText: '开始生成', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }

  generating.value = true
  try {
    const result = await generateReview({ date, use_llm: useLlm.value })
    const pushHint =
      result.attempted > 0 ? (result.pushed ? '，通知已推送' : '，通知推送失败') : ''
    ElMessage.success(
      `复盘已生成：${result.trade_date}${result.llm_used ? '（含 AI 解读）' : ''}${pushHint}`,
    )
    await refreshAll(result.trade_date)
  } catch {
    // 失败已由拦截器提示（422 参数非法 / 503 数据库不可用 / 500 生成失败）
  } finally {
    generating.value = false
  }
}

// ---- 展示辅助 ----
function toNum(value: number | null | undefined): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function dateLabel(row: MarketReview) {
  return row.llm_used ? `${row.trade_date} · AI` : row.trade_date
}

/** 毫秒时间戳 → 本地时间 YYYY-MM-DD HH:mm:ss */
function fmtDateTime(ts: number | null | undefined) {
  if (ts == null) return '—'
  const d = new Date(ts)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(
    d.getHours(),
  )}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

function fmtPrice(value: number | null | undefined) {
  const n = toNum(value)
  return n == null ? '—' : n.toFixed(2)
}

function fmtCount(value: number | null | undefined) {
  const n = toNum(value)
  return n == null
    ? '—'
    : n.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}

function fmtPct(value: number | null | undefined) {
  const n = toNum(value)
  if (n == null) return '—'
  const sign = n > 0 ? '+' : ''
  return `${sign}${n.toFixed(2)}%`
}

/** 元 → 亿元（与后端 markdown 口径一致） */
function fmtYi(value: number | null | undefined) {
  const n = toNum(value)
  return n == null ? '—' : `${(n / 1e8).toFixed(2)} 亿`
}

/** 上涨占比 0–1 → 百分比 */
function fmtRatio(value: number | null | undefined) {
  const n = toNum(value)
  return n == null ? '—' : `${(n * 100).toFixed(2)}%`
}

function fmtStreak(value: number | null | undefined) {
  const n = toNum(value)
  if (n == null || n <= 0) return '—'
  return `${n} 板`
}

onMounted(() => {
  void refreshAll()
})
</script>

<style scoped>
.review-page {
  display: flex;
  flex-direction: column;
  gap: var(--sp-lg);
  flex: 1;
  min-width: 0;
}
.toolbar__label {
  font-size: 13px;
  color: var(--text-secondary);
}
.toolbar__hint {
  font-size: 12px;
  color: var(--text-disabled);
}
.toolbar__meta {
  font-size: 12px;
  color: var(--text-disabled);
}
.llm-check {
  margin: 0;
}
.empty-panel {
  min-height: 240px;
}

/* 指数卡片 */
.index-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: var(--sp-lg);
}
.index-card {
  padding: var(--sp-lg) var(--sp-xl);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.index-card__name {
  font-size: 13px;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.index-card__price {
  font-size: 24px;
  font-weight: 700;
  line-height: 1.1;
}
.index-card__change {
  min-height: 22px;
}

/* 市场广度 */
.breadth {
  display: flex;
  flex-direction: column;
  gap: var(--sp-lg);
}
.breadth-bar {
  display: flex;
  height: 10px;
  border-radius: var(--r-full);
  overflow: hidden;
  background: var(--bg-surface-hover);
}
.breadth-bar__seg {
  height: 100%;
  transition: width 0.3s ease;
}
.breadth-bar__seg--up {
  background: var(--rise);
}
.breadth-bar__seg--flat {
  background: var(--text-disabled);
}
.breadth-bar__seg--down {
  background: var(--fall);
}
.breadth-legend {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-xl);
  font-size: 13px;
  color: var(--text-secondary);
}
.breadth-legend b {
  margin-left: 4px;
  color: var(--text-primary);
}
.legend-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  margin-right: 6px;
  border-radius: 50%;
}
.legend-dot--up {
  background: var(--rise);
}
.legend-dot--flat {
  background: var(--text-disabled);
}
.legend-dot--down {
  background: var(--fall);
}
.breadth-stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: var(--sp-md);
}
.breadth-stat {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: var(--sp-md) var(--sp-lg);
  background: var(--bg-surface-hover);
  border-radius: var(--r-md);
}
.breadth-stat__label {
  font-size: 12px;
  color: var(--text-secondary);
}
.breadth-stat__value {
  font-size: 18px;
  font-weight: 600;
}

/* 板块双表 */
.sector-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
  gap: var(--sp-lg);
}

/* 新闻 */
.news-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
}
.news-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: var(--sp-md) 0;
  border-bottom: 1px solid var(--border-base);
}
.news-item:first-child {
  padding-top: 0;
}
.news-item:last-child {
  padding-bottom: 0;
  border-bottom: none;
}
.news-title {
  font-size: 13px;
  color: var(--text-primary);
  text-decoration: none;
}
a.news-title:hover {
  color: var(--accent-hover);
  text-decoration: underline;
}
.news-meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-md);
  font-size: 12px;
  color: var(--text-secondary);
}

/* 复盘正文 */
.review-md {
  margin: 0;
  padding: var(--sp-lg);
  max-height: 720px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--font-mono);
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-primary);
}

.empty-text {
  margin: 0;
  padding: var(--sp-lg) 0;
  text-align: center;
  font-size: 13px;
  color: var(--text-disabled);
}
.dim {
  color: var(--text-disabled);
}
</style>
