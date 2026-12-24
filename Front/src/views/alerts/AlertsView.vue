<template>
  <div class="alerts-page">
    <div class="panel">
      <el-tabs v-model="activeTab" class="alerts-tabs">
        <!-- 规则 -->
        <el-tab-pane label="规则" name="rules">
          <div class="toolbar">
            <span class="tab-hint">非管理员仅可见本人规则</span>
            <span class="spacer"></span>
            <el-button
              v-permission="'alert:manage'"
              type="primary"
              size="small"
              :icon="Plus"
              @click="openCreate"
            >
              新建规则
            </el-button>
          </div>

          <el-table
            v-loading="rulesLoading"
            :data="rules"
            stripe
            empty-text="暂无预警规则"
            style="width: 100%"
          >
            <el-table-column label="规则名" prop="name" min-width="150" />
            <el-table-column label="股票" min-width="150">
              <template #default="{ row }">
                <div class="cell-stock">
                  <span class="nm mono">{{ codeText(row) }}</span>
                  <span class="cd">{{ row.stock_name || '—' }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="条件" prop="condition" min-width="160" />
            <el-table-column label="类型" width="110" align="center">
              <template #default="{ row }">
                <span class="badge badge--default">{{ ruleTypeLabel(row.rule_type) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="周期" width="80" align="center">
              <template #default="{ row }">
                <span class="num">{{ klLabel(row.kl_type) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="启用" width="74" align="center">
              <template #default="{ row }">
                <el-switch
                  v-model="row.enabled"
                  :disabled="!canManage"
                  @change="(v: boolean) => onToggleRule(row, v)"
                />
              </template>
            </el-table-column>
            <el-table-column label="触发次数" prop="trigger_count" width="88" align="right" class-name="col-num">
              <template #default="{ row }">
                <span class="num">{{ row.trigger_count }}</span>
              </template>
            </el-table-column>
            <el-table-column label="最近触发" width="132">
              <template #default="{ row }">
                <span class="num dim">{{ fmtDateTime(row.last_triggered_at) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="228" align="right">
              <template #default="{ row }">
                <el-button
                  v-permission="'alert:manage'"
                  link
                  type="primary"
                  size="small"
                  @click="openEdit(row)"
                >编辑</el-button>
                <el-button
                  v-permission="'alert:manage'"
                  link
                  type="primary"
                  size="small"
                  :loading="testingId === row.id"
                  @click="onTest(row)"
                >测试</el-button>
                <el-button link type="info" size="small" @click="openTriggers(row)">触发记录</el-button>
                <el-button
                  v-permission="'alert:manage'"
                  link
                  type="danger"
                  size="small"
                  @click="onDelete(row)"
                >删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>

        <!-- 站内通知 -->
        <el-tab-pane :label="`站内通知${unreadCount ? ' · ' + unreadCount : ''}`" name="notices">
          <div class="toolbar">
            <el-switch v-model="unreadOnly" active-text="仅未读" @change="loadNotifications" />
            <span class="spacer"></span>
            <el-button size="small" :disabled="!unreadCount" @click="onMarkAllRead">
              全部已读
            </el-button>
          </div>

          <div v-loading="notiLoading" class="notice-list">
            <div v-if="!notifications.length" class="empty-wrap">
              <EmptyState description="暂无通知" />
            </div>
            <div
              v-for="n in notifications"
              :key="n.id"
              class="notice-item"
              :class="n.read_at == null ? 'is-unread' : 'is-read'"
            >
              <span class="unread-dot" :class="{ 'is-read': n.read_at != null }"></span>
              <div class="notice-body">
                <span class="notice-title">{{ n.title }}</span>
                <span class="notice-text">{{ cleanBody(n.body) }}</span>
                <span class="notice-meta">
                  {{ fmtDateTime(n.created_at) }}
                  <template v-if="n.ref_type"> · 关联 {{ n.ref_type }} #{{ n.ref_id }}</template>
                </span>
              </div>
              <el-button
                v-if="n.read_at == null"
                link
                type="primary"
                size="small"
                @click="onMarkRead(n)"
              >标记已读</el-button>
            </div>
          </div>
        </el-tab-pane>
      </el-tabs>
    </div>

    <RuleDialog v-model="dialogVisible" :rule="editingRule" @saved="loadRules" />

    <!-- 触发明细 -->
    <el-dialog
      v-model="triggersVisible"
      :title="`触发记录 · ${triggersRule?.name || ''}`"
      width="720px"
      append-to-body
    >
      <el-table
        v-loading="triggersLoading"
        :data="triggers"
        size="small"
        empty-text="暂无触发记录"
        max-height="420"
      >
        <el-table-column label="触发时间" width="150">
          <template #default="{ row }">
            <span class="num">{{ fmtDateTime(row.triggered_at) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="代码" width="110">
          <template #default="{ row }">
            <span class="mono">{{ row.code }}</span>
          </template>
        </el-table-column>
        <el-table-column label="触发原因 / 快照" min-width="360">
          <template #default="{ row }">
            <div class="trigger-cell">
              <span>{{ row.message }}</span>
              <span class="num dim">{{ snapshotText(row.snapshot) }}</span>
            </div>
          </template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button @click="triggersVisible = false">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { Plus } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import EmptyState from '@/components/ui/EmptyState.vue'
import RuleDialog from './RuleDialog.vue'
import * as alertsApi from '@/api/modules/alerts'
import { useAuthStore } from '@/stores/auth'
import type { AlertNotification, AlertRule, AlertTrigger } from '@/api/types'

const auth = useAuthStore()
/** 后端 enable/disable 等写接口要求 alert:manage：无权限时开关仅展示、不可操作 */
const canManage = computed(() => auth.hasPerm('alert:manage'))

const activeTab = ref<'rules' | 'notices'>('rules')
const rules = ref<AlertRule[]>([])
const notifications = ref<AlertNotification[]>([])
const rulesLoading = ref(false)
const notiLoading = ref(false)
const unreadOnly = ref(false)
const testingId = ref<number | null>(null)

const unreadCount = computed(
  () => notifications.value.filter((n) => n.read_at == null).length,
)

async function loadRules() {
  rulesLoading.value = true
  try {
    rules.value = await alertsApi.getRules()
  } catch {
    // handled
  } finally {
    rulesLoading.value = false
  }
}

async function loadNotifications() {
  notiLoading.value = true
  try {
    notifications.value = await alertsApi.getNotifications(unreadOnly.value)
  } catch {
    // handled
  } finally {
    notiLoading.value = false
  }
}

onMounted(() => {
  loadRules()
  loadNotifications()
})

// --- 规则操作 ---
const dialogVisible = ref(false)
const editingRule = ref<AlertRule | null>(null)

function openCreate() {
  editingRule.value = null
  dialogVisible.value = true
}
function openEdit(row: AlertRule) {
  editingRule.value = { ...row }
  dialogVisible.value = true
}

async function onToggleRule(row: AlertRule, enabled: boolean) {
  // 后端 enable/disable 需要 alert:manage；无权限时回退开关且不发请求。
  if (!canManage.value) {
    row.enabled = !enabled
    return
  }
  try {
    await (enabled ? alertsApi.enableRule(row.id) : alertsApi.disableRule(row.id))
    ElMessage.success(enabled ? '已启用' : '已停用')
  } catch {
    row.enabled = !enabled
  }
}

async function onDelete(row: AlertRule) {
  try {
    await ElMessageBox.confirm(`确定删除规则「${row.name}」？`, '删除确认', {
      type: 'warning',
      confirmButtonText: '删除',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  try {
    await alertsApi.deleteRule(row.id)
    ElMessage.success('已删除')
    loadRules()
  } catch {
    // handled
  }
}

async function onTest(row: AlertRule) {
  testingId.value = row.id
  try {
    const res = await alertsApi.testRule(row.id)
    await ElMessageBox.alert(res.reason || '无可用行情', res.triggered ? '条件已满足' : '未触发', {
      type: res.triggered ? 'success' : 'info',
      confirmButtonText: '知道了',
    })
  } catch {
    // handled
  } finally {
    testingId.value = null
  }
}

// --- 触发明细 ---
const triggersVisible = ref(false)
const triggersRule = ref<AlertRule | null>(null)
const triggers = ref<AlertTrigger[]>([])
const triggersLoading = ref(false)

async function openTriggers(row: AlertRule) {
  triggersRule.value = row
  triggersVisible.value = true
  triggersLoading.value = true
  try {
    triggers.value = await alertsApi.getTriggers(row.id)
  } catch {
    triggers.value = []
  } finally {
    triggersLoading.value = false
  }
}

// --- 通知操作 ---
async function onMarkRead(n: AlertNotification) {
  try {
    await alertsApi.markRead(n.id)
    // 重新拉取：仅在未读视图下，已读条目应立即从列表消失。
    await loadNotifications()
  } catch {
    // handled
  }
}

async function onMarkAllRead() {
  try {
    await alertsApi.markAllRead()
    await loadNotifications()
    ElMessage.success('已全部标记为已读')
  } catch {
    // handled
  }
}

// --- 辅助 ---
const RULE_TYPE_LABELS: Record<string, string> = {
  price_above: '价格高于',
  price_below: '价格低于',
  price_cross_below: '价格下破',
  price_cross_above: '价格上破',
  pct_change: '涨跌幅',
  volume_ratio: '量比',
  ma_cross: '均线金叉',
  macd_cross: 'MACD 金叉',
  rsi_threshold: 'RSI 阈值',
  bsp_new: '新买卖点',
  pattern_new: '新形态',
  strategy_new: '新策略信号',
  monitor_pnl: '监控浮亏',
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

function ruleTypeLabel(ruleType: string): string {
  return RULE_TYPE_LABELS[ruleType] || ruleType || '—'
}

function klLabel(kl: string): string {
  if (!kl) return '—'
  return KL_LABELS[kl] || kl
}

function codeText(row: AlertRule): string {
  if (row.codes?.length) return row.codes.join(', ')
  return row.code || '—'
}

function cleanBody(body: string): string {
  return (body || '').replace(/\*\*/g, '').replace(/\n{3,}/g, '\n\n').trim()
}

function snapshotText(snapshot: Record<string, unknown> | null): string {
  if (!snapshot) return ''
  const parts: string[] = []
  const price = snapshot.price
  if (typeof price === 'number') parts.push(`现价 ${price.toFixed(2)}`)
  const pnl = snapshot.pnl_pct
  if (typeof pnl === 'number') parts.push(`盈亏 ${pnl > 0 ? '+' : ''}${pnl.toFixed(2)}%`)
  const date = snapshot.date
  if (typeof date === 'string' && date) parts.push(date)
  return parts.join(' · ')
}

function fmtDateTime(ts: number | null): string {
  if (ts == null) return '—'
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}
</script>

<style scoped>
.alerts-page {
  display: flex;
  flex-direction: column;
  gap: var(--sp-lg);
  flex: 1;
}

.alerts-tabs :deep(.el-tabs__header) {
  margin: 0 0 0;
  padding: 0 var(--sp-lg);
  border-bottom: 1px solid var(--border-base);
}
.alerts-tabs :deep(.el-tabs__nav-wrap::after) {
  display: none;
}
.alerts-tabs :deep(.el-tab-pane) {
  padding: 0 var(--sp-lg) var(--sp-lg);
}

.toolbar {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
  padding: var(--sp-md) 0;
}
.toolbar .spacer {
  flex: 1;
}
.tab-hint {
  font-size: 12px;
  color: var(--text-disabled);
}

.cell-stock {
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}
.cell-stock .nm {
  color: var(--text-primary);
  font-weight: 600;
}
.cell-stock .cd {
  color: var(--text-disabled);
  font-size: 11px;
}
.dim {
  color: var(--text-disabled);
}

.trigger-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 12px;
}

/* 通知列表 */
.notice-list {
  padding: 4px 0;
  min-height: 120px;
}
.empty-wrap {
  padding: 32px 0;
}
.notice-item {
  display: flex;
  align-items: flex-start;
  gap: 14px;
  padding: 12px var(--sp-lg);
  border-bottom: 1px solid var(--border-base);
}
.notice-item:last-child {
  border-bottom: none;
}
.notice-item.is-unread {
  background: var(--bg-surface-hover);
}
.notice-item.is-unread .notice-title {
  font-weight: 600;
}
.notice-item .notice-body {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}
.notice-item .notice-title {
  font-size: 13px;
  color: var(--text-primary);
}
.notice-item.is-read .notice-title {
  color: var(--text-secondary);
  font-weight: 400;
}
.notice-item .notice-text {
  font-size: 12px;
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}
.notice-item .notice-meta {
  font-size: 11px;
  color: var(--text-disabled);
}
.unread-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--accent-base);
  flex-shrink: 0;
  margin-top: 6px;
}
.unread-dot.is-read {
  background: transparent;
}
</style>
