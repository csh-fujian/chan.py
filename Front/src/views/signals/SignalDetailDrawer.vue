<template>
  <el-drawer
    v-model="visibleRef"
    title="信号详情"
    direction="rtl"
    size="640px"
    append-to-body
  >
    <div v-loading="loading" class="drawer-body">
      <template v-if="detail">
        <!-- 头部：代码 / 类型 / 方向 / 状态 / 评分 -->
        <div class="drawer-head">
          <div class="cell-stock">
            <span class="nm mono">{{ detail.code }}</span>
            <span class="cd">{{ kindLabel(detail.kind) }} · {{ detail.source_ref || '—' }}</span>
          </div>
          <span class="spacer"></span>
          <span class="badge badge--default">{{ detail.type || '—' }}</span>
          <span class="badge" :class="directionClass(detail.direction)">
            {{ directionLabel(detail.direction) }}
          </span>
          <span class="badge" :class="statusClass(detail.status)">
            {{ statusLabel(detail.status) }}
          </span>
          <span v-if="detail.grade_score != null" class="badge badge--accent mono">
            评分 {{ detail.grade_score.toFixed(1) }}
          </span>
        </div>

        <!-- 基础信息 -->
        <div class="signal-card">
          <div class="info-row">
            <label>首次出现</label>
            <span class="num">{{ fmtDateTime(detail.first_seen_at) }}</span>
          </div>
          <div class="info-row">
            <label>最近变化</label>
            <span class="num">{{ fmtDateTime(detail.last_seen_at) }}</span>
          </div>
          <div class="info-row">
            <label>信号时间键</label>
            <span class="num">{{ detail.time_key || '—' }}</span>
          </div>
          <div class="info-row">
            <label>周期</label>
            <span class="num">{{ klLabel(detail.kl_type) }}</span>
          </div>
          <div v-if="detail.closed_at != null" class="info-row">
            <label>关闭时间</label>
            <span class="num">{{ fmtDateTime(detail.closed_at) }}</span>
          </div>
        </div>

        <!-- 完整 payload（买卖点含止损/目标；策略含任务与参考价） -->
        <div class="section-title">信号数据</div>
        <div class="signal-card payload-card">
          <div v-for="[key, value] in payloadEntries" :key="key" class="info-row">
            <label :title="key">{{ payloadLabel(key) }}</label>
            <span class="num payload-value" :title="fmtPayloadValue(key, value)">
              {{ fmtPayloadValue(key, value) }}
            </span>
          </div>
          <div v-if="!payloadEntries.length" class="empty-line">无附加数据</div>
        </div>

        <!-- 全部周期结果 -->
        <div class="section-title">周期结果</div>
        <el-table
          :data="outcomes"
          size="small"
          row-key="horizon"
          empty-text="暂无评估结果"
          class="outcome-table"
        >
          <el-table-column label="周期" width="56" align="center">
            <template #default="{ row }">
              <span class="badge badge--default mono">T+{{ row.horizon }}</span>
            </template>
          </el-table-column>
          <el-table-column label="入场日 / 价" width="118">
            <template #default="{ row }">
              <div class="outcome-cell">
                <span class="num">{{ row.entry_date || '—' }}</span>
                <span class="num sub">{{ fmtPrice(row.entry_price) }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="评估日" width="90">
            <template #default="{ row }">
              <span class="num">{{ row.eval_date || '—' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="收益 / 超额" width="104" align="right" class-name="col-num">
            <template #default="{ row }">
              <div class="outcome-cell">
                <span class="num" :class="pctClass(row.return_pct)">
                  {{ fmtPct(row.return_pct) }}
                </span>
                <span class="num sub" :class="pctClass(row.excess_pct)">
                  超额 {{ fmtPct(row.excess_pct) }}
                </span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="方向" width="64" align="center">
            <template #default="{ row }">
              <span v-if="row.direction_correct == null" class="dim">—</span>
              <span v-else class="badge" :class="row.direction_correct ? 'badge--rise' : 'badge--fall'">
                {{ row.direction_correct ? '是' : '否' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="止损 / 目标" width="84" align="center">
            <template #default="{ row }">
              <span class="num dim">{{ hitLabel(row) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="状态" min-width="70" align="center">
            <template #default="{ row }">
              <span class="badge" :class="row.status === 'ok' ? 'badge--default' : 'badge--warning'">
                {{ outcomeStatusLabel(row.status) }}
              </span>
            </template>
          </el-table-column>
        </el-table>

        <!-- 近期公告与新闻（详情接口附带 news；旧后端缺省时显示空态，不影响抽屉） -->
        <div class="section-title">近期公告与新闻</div>
        <div class="signal-card news-card">
          <div v-if="newsItems.length" class="news-list">
            <div v-for="item in newsItems" :key="item.id" class="news-item">
              <a
                v-if="safeNewsUrl(item.url)"
                class="news-item__title"
                :href="safeNewsUrl(item.url)"
                target="_blank"
                rel="noopener noreferrer"
                :title="item.title"
              >
                {{ item.title || '—' }}
              </a>
              <span v-else class="news-item__title">{{ item.title || '—' }}</span>
              <div class="news-item__meta">
                <span class="num">{{ fmtNewsDate(item.published_at) }}</span>
                <span v-if="item.source" class="dim">{{ item.source }}</span>
                <span v-if="item.code" class="mono dim">{{ item.code }}</span>
              </div>
              <p v-if="item.summary" class="news-item__summary">{{ item.summary }}</p>
            </div>
          </div>
          <div v-else class="empty-line">暂无相关公告或新闻</div>
        </div>
      </template>
      <EmptyState v-else-if="!loading" description="信号不存在或已删除" />
    </div>

    <template #footer>
      <el-button @click="visibleRef = false">关闭</el-button>
      <el-button
        v-if="detail && detail.status !== 'closed'"
        type="danger"
        plain
        :loading="closing"
        @click="onCloseSignal"
      >
        关闭信号
      </el-button>
    </template>
  </el-drawer>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import EmptyState from '@/components/ui/EmptyState.vue'
import { closeSignal, getSignal } from '@/api/modules/signals'
import type { SignalEvent } from '@/api/types'

const props = defineProps<{
  visible: boolean
  eventId: number | null
}>()
const emit = defineEmits<{
  'update:visible': [v: boolean]
  changed: []
}>()

const visibleRef = ref(props.visible)
watch(
  () => props.visible,
  (v) => (visibleRef.value = v),
)
watch(visibleRef, (v) => emit('update:visible', v))

const detail = ref<SignalEvent | null>(null)
const loading = ref(false)
const closing = ref(false)
let loadSeq = 0

const payloadEntries = computed<[string, unknown][]>(() =>
  Object.entries(detail.value?.payload || {}),
)

const outcomes = computed(() =>
  [...(detail.value?.outcomes || [])].sort((a, b) => a.horizon - b.horizon),
)

/** 详情附带的新闻；旧后端无 news 字段时为空数组（抽屉照常展示） */
const newsItems = computed(() => detail.value?.news || [])

/** 只把 http/https 链接渲染成可点击链接，避免 javascript:/data: 等协议。 */
function safeNewsUrl(url?: string | null): string {
  const text = (url || '').trim()
  return /^https?:\/\//i.test(text) ? text : ''
}

async function loadDetail(id: number) {
  const seq = ++loadSeq
  loading.value = true
  try {
    const res = await getSignal(id)
    if (seq !== loadSeq) return
    detail.value = res
  } catch (e) {
    if (seq !== loadSeq) return
    console.warn('[SignalDetailDrawer] 信号详情加载失败', { id, error: e })
    detail.value = null
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

watch(
  [visibleRef, () => props.eventId],
  ([visible, id]) => {
    if (visible && id != null) {
      loadDetail(id)
    } else if (!visible) {
      loadSeq++
      detail.value = null
    }
  },
)

async function onCloseSignal() {
  const current = detail.value
  if (!current) return
  try {
    await ElMessageBox.confirm(
      `确定关闭信号「${current.code} ${current.type || ''}」？关闭后不再参与后续评估提醒。`,
      '关闭信号',
      {
        type: 'warning',
        confirmButtonText: '关闭信号',
        cancelButtonText: '取消',
      },
    )
  } catch {
    return
  }
  closing.value = true
  try {
    await closeSignal(current.id)
    ElMessage.success('信号已关闭')
    emit('changed')
    await loadDetail(current.id)
  } catch {
    // 错误已由拦截器统一提示
  } finally {
    closing.value = false
  }
}

// ---- 展示辅助 ----
const KIND_LABELS: Record<string, string> = {
  bsp: '买卖点',
  pattern: '形态',
  strategy: '策略',
  monitor: '监控',
}

const STATUS_LABELS: Record<string, string> = {
  active: '活跃',
  closed: '已关闭',
  invalidated: '已失效',
}

/** kl_type 展示映射：兼容前端词表与后端 DuckDB 枚举名（K_DAY 等 legacy 值） */
const KL_LABELS: Record<string, string> = {
  D: '日线',
  W: '周线',
  M: '月线',
  '60m': '60分钟',
  '30m': '30分钟',
  '15m': '15分钟',
  '5m': '5分钟',
  '1m': '1分钟',
  '1h': '60分钟',
  K_DAY: '日线',
  K_WEEK: '周线',
  K_MON: '月线',
  K_60M: '60分钟',
  K_30M: '30分钟',
  K_15M: '15分钟',
  K_5M: '5分钟',
  K_1M: '1分钟',
  '1d': '日线',
  '1w': '周线',
  '1M': '月线',
}

/** payload 键 → 中文标签（未知键原样展示） */
const PAYLOAD_LABELS: Record<string, string> = {
  price: '价格',
  stop: '止损价',
  target: '目标价',
  entry_point: '入场点',
  ladder: '确认阶梯',
  is_sure: '已确认',
  bsp_date: '买卖点日期',
  score: '评分',
  qual: '质量',
  predict: '预测',
  source_ref: '来源',
  task_id: '策略任务',
  state: '策略状态',
  entry_ref_price: '入场参考价',
  stop_ref_price: '止损参考价',
  monitor_id: '监控记录',
}

const OUTCOME_STATUS_LABELS: Record<string, string> = {
  ok: '正常',
  unfillable: '无法成交',
  no_data: '无数据',
  pending: '待评估',
}

const PRICE_KEYS = new Set([
  'price',
  'stop',
  'target',
  'entry_point',
  'entry_ref_price',
  'stop_ref_price',
])

function kindLabel(kind: string): string {
  return KIND_LABELS[kind] || kind || '—'
}
function statusLabel(status: string): string {
  return STATUS_LABELS[status] || status || '—'
}
function statusClass(status: string): string {
  if (status === 'active') return 'badge--accent'
  if (status === 'closed') return 'badge--disabled'
  if (status === 'invalidated') return 'badge--warning'
  return 'badge--default'
}
function directionLabel(direction: string): string {
  if (direction === 'buy') return '买'
  if (direction === 'sell') return '卖'
  return '中性'
}
function directionClass(direction: string): string {
  if (direction === 'buy') return 'badge--rise'
  if (direction === 'sell') return 'badge--fall'
  return 'badge--default'
}
function klLabel(kl: string): string {
  return KL_LABELS[kl] || kl || '—'
}
function outcomeStatusLabel(status: string): string {
  return OUTCOME_STATUS_LABELS[status] || status || '—'
}

function payloadLabel(key: string): string {
  return PAYLOAD_LABELS[key] || key
}

function fmtPayloadValue(key: string, value: unknown): string {
  if (value == null) return '—'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'number') {
    if (PRICE_KEYS.has(key)) return value.toFixed(2)
    return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(4)))
  }
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  return String(value)
}

function hitLabel(row: { hit_stop: boolean | null; hit_target: boolean | null }): string {
  if (row.hit_stop == null && row.hit_target == null) return '—'
  const parts: string[] = []
  if (row.hit_stop) parts.push('止损')
  if (row.hit_target) parts.push('目标')
  return parts.length ? parts.join(' / ') : '未命中'
}

function fmtPrice(value: number | null | undefined): string {
  return value == null ? '—' : value.toFixed(2)
}

function fmtPct(value: number | null | undefined): string {
  if (value == null) return '—'
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`
}

function pctClass(value: number | null | undefined): string {
  if (value == null || value === 0) return ''
  return value > 0 ? 'text-rise' : 'text-fall'
}

function fmtDateTime(ts: number | null): string {
  if (ts == null) return '—'
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** 新闻发布时间只展示日期（ms → 本地 YYYY-MM-DD） */
function fmtNewsDate(ts: number | null): string {
  if (ts == null) return '—'
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}
</script>

<style scoped>
.drawer-body {
  min-height: 160px;
}
.drawer-head {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
  margin-bottom: var(--sp-lg);
  flex-wrap: wrap;
}
.cell-stock {
  display: flex;
  flex-direction: column;
  line-height: 1.3;
}
.cell-stock .nm {
  color: var(--text-primary);
  font-size: 16px;
  font-weight: 600;
}
.cell-stock .cd {
  color: var(--text-disabled);
  font-size: 11px;
}
.signal-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
  padding: var(--sp-md);
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
  margin-bottom: var(--sp-lg);
}
.payload-card {
  gap: 6px;
}
.info-row {
  display: flex;
  align-items: flex-start;
  font-size: 13px;
}
.info-row label {
  width: 96px;
  flex-shrink: 0;
  color: var(--text-secondary);
}
.info-row .num {
  color: var(--text-primary);
  min-width: 0;
  word-break: break-all;
}
.payload-value {
  flex: 1;
}
.section-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
  margin: 0 0 var(--sp-sm);
}
.outcome-table {
  width: 100%;
}
.outcome-cell {
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}
.outcome-cell .sub {
  font-size: 11px;
  color: var(--text-disabled);
}
.dim {
  color: var(--text-disabled);
}
.empty-line {
  color: var(--text-disabled);
  font-size: 12px;
}

/* 近期公告与新闻 */
.news-card {
  margin-top: 0;
  gap: var(--sp-md);
}
.news-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-md);
}
.news-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-bottom: var(--sp-sm);
  border-bottom: 1px dashed var(--border-base);
}
.news-item:last-child {
  padding-bottom: 0;
  border-bottom: none;
}
.news-item__title {
  color: var(--text-primary);
  font-size: 13px;
  line-height: 1.45;
  text-decoration: none;
  word-break: break-word;
}
a.news-item__title:hover {
  color: var(--accent-hover);
  text-decoration: underline;
}
.news-item__meta {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
  font-size: 11px;
  color: var(--text-secondary);
}
.news-item__summary {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
</style>
