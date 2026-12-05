<template>
  <div class="notify-panel">
    <!-- ================= 1. 渠道状态 ================= -->
    <section class="nr-section">
      <div class="nr-section__head">
        <span class="nr-section__title">渠道状态</span>
        <span class="nr-section__hint">「已配置」表示环境变量/运行时实例就绪，不等于可用</span>
        <span class="spacer"></span>
        <el-button size="small" :loading="channelsLoading" @click="loadChannels">刷新</el-button>
      </div>

      <div v-loading="channelsLoading" class="channel-row">
        <div v-for="ch in channels" :key="ch.name" class="channel-item">
          <span class="channel-name">{{ channelLabel(ch.name) }}</span>
          <span class="badge" :class="ch.configured ? 'badge--accent' : 'badge--disabled'">
            {{ ch.configured ? '已配置' : '未配置' }}
          </span>
          <el-button
            link
            type="primary"
            size="small"
            :loading="testingChannel === ch.name"
            @click="onTestChannel(ch.name)"
          >
            发送测试
          </el-button>
        </div>
        <span v-if="!channels.length && !channelsLoading" class="nr-section__hint">暂无渠道信息</span>
      </div>

      <!-- 测试结果（{ok, error, latency_ms}） -->
      <div v-if="testResult" class="test-result" :class="testResult.ok ? 'is-ok' : 'is-fail'">
        <el-icon><CircleCheckFilled v-if="testResult.ok" /><CircleCloseFilled v-else /></el-icon>
        <span>
          {{ channelLabel(testResult.channel) }}：
          {{ testResult.ok ? `发送成功（${testResult.latency_ms} ms）` : `发送失败${testResult.error ? ' · ' + testResult.error : ''}` }}
        </span>
        <span class="spacer"></span>
        <el-icon class="test-result__close" @click="testResult = null"><Close /></el-icon>
      </div>
    </section>

    <!-- ================= 2. 事件路由 ================= -->
    <section class="nr-section">
      <div class="nr-section__head">
        <span class="nr-section__title">事件路由</span>
        <span class="nr-section__hint">按事件类型选择渠道与最低角色；未启用 = 不投递</span>
        <span class="spacer"></span>
        <el-button size="small" :loading="routesLoading" @click="loadRoutes">刷新</el-button>
      </div>

      <div v-if="routesLoadFailed" class="load-warning">以下为默认值，未从服务器读取</div>

      <el-table
        v-loading="routesLoading"
        :data="routes"
        row-key="event_type"
        stripe
        empty-text="暂无路由"
        style="width: 100%"
      >
        <el-table-column label="事件类型" min-width="150">
          <template #default="{ row }">
            <div class="event-cell">
              <span>{{ eventLabel(row.event_type) }}</span>
              <span class="event-code mono">{{ row.event_type }}</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="渠道" min-width="300">
          <template #default="{ row }">
            <el-select
              v-model="row.channels"
              multiple
              collapse-tags
              collapse-tags-tooltip
              size="small"
              placeholder="选择渠道"
              style="width: 100%"
            >
              <el-option
                v-for="c in channelOptions"
                :key="c.value"
                :label="c.label"
                :value="c.value"
              />
            </el-select>
          </template>
        </el-table-column>
        <el-table-column label="最低角色" width="140">
          <template #default="{ row }">
            <el-select v-model="row.min_role" size="small" style="width: 100%">
              <el-option v-for="r in ROLE_OPTIONS" :key="r.value" :label="r.label" :value="r.value" />
            </el-select>
          </template>
        </el-table-column>
        <el-table-column label="启用" width="80" align="center">
          <template #default="{ row }">
            <el-switch v-model="row.enabled" />
          </template>
        </el-table-column>
        <el-table-column label="操作" width="90" align="right">
          <template #default="{ row }">
            <el-button
              link
              type="primary"
              size="small"
              :loading="savingType === row.event_type"
              :disabled="routesLoadFailed"
              @click="onSaveRoute(row)"
            >
              保存
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <!-- ================= 3. 投递记录 ================= -->
    <section class="nr-section">
      <div class="nr-section__head">
        <span class="nr-section__title">投递记录</span>
        <span class="nr-section__hint">最近 100 条，最新在前</span>
        <span class="spacer"></span>
        <el-select
          v-model="deliveryStatus"
          size="small"
          clearable
          placeholder="全部状态"
          style="width: 130px"
          @change="loadDeliveries"
        >
          <el-option v-for="s in STATUS_OPTIONS" :key="s.value" :label="s.label" :value="s.value" />
        </el-select>
        <el-button size="small" :loading="deliveriesLoading" @click="loadDeliveries">刷新</el-button>
      </div>

      <el-table
        v-loading="deliveriesLoading"
        :data="deliveries"
        row-key="id"
        stripe
        empty-text="暂无投递记录"
        style="width: 100%"
      >
        <el-table-column label="时间" width="150">
          <template #default="{ row }">
            <span class="mono dim">{{ fmtDateTime(row.created_at) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="事件" min-width="140">
          <template #default="{ row }">
            <span>{{ row.event_type ? eventLabel(row.event_type) : '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="渠道" width="110">
          <template #default="{ row }">
            <span>{{ row.channel ? channelLabel(row.channel) : '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="目标" min-width="120">
          <template #default="{ row }">
            <span class="mono dim">{{ row.target || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90" align="center">
          <template #default="{ row }">
            <span v-if="isKnownStatus(row.status)" class="badge" :class="statusBadgeClass(row.status)">
              {{ statusLabel(row.status) }}
            </span>
            <span v-else>{{ row.status || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="错误" min-width="200">
          <template #default="{ row }">
            <el-tooltip v-if="row.error" :content="row.error" placement="top" :show-after="200">
              <span class="error-text">{{ truncate(row.error, 40) }}</span>
            </el-tooltip>
            <span v-else class="dim">—</span>
          </template>
        </el-table-column>
      </el-table>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { CircleCheckFilled, CircleCloseFilled, Close } from '@element-plus/icons-vue'
import * as notifyApi from '@/api/modules/notify'
import type { NotifyChannel, NotifyDelivery, NotifyRoute } from '@/api/types'

/**
 * 通知路由面板（仅 notify:manage 可见，挂载于系统页）。
 * 路由写操作无 PG 时后端 503，错误文案由 client 拦截器展示。
 */

// ---- 词表（与后端 WebAPI/notify/route_store.py / channels 保持一致） ----
const CHANNEL_OPTIONS = [
  { value: 'in_app', label: '站内' },
  { value: 'wecom_webhook', label: '企微群' },
  { value: 'wecom_bot', label: '企微私聊' },
  { value: 'feishu_webhook', label: '飞书' },
  { value: 'dingtalk_webhook', label: '钉钉' },
  { value: 'email', label: '邮件' },
]

const ROLE_OPTIONS = [
  { value: 'viewer', label: '查看者' },
  { value: 'trader', label: '交易员' },
  { value: 'admin', label: '管理员' },
]

const STATUS_OPTIONS = [
  { value: 'ok', label: '成功' },
  { value: 'failed', label: '失败' },
  // push_scheduler 的任务推送写 status="error"（与 notifier 的 failed 语义相同）
  { value: 'error', label: '失败' },
  { value: 'skipped', label: '跳过' },
]

/** 事件类型中文名 + 缺省路由（GET /notify/routes 无 PG 时返回空，用种子默认值兜底） */
const EVENT_DEFS: Array<{ type: string; label: string; channels: string[]; minRole: string }> = [
  { type: 'signal.new_bsp', label: '新买卖点', channels: ['in_app'], minRole: 'viewer' },
  { type: 'signal.new_pattern', label: '新形态', channels: ['in_app'], minRole: 'viewer' },
  { type: 'signal.new_strategy', label: '新策略信号', channels: ['in_app'], minRole: 'viewer' },
  { type: 'alert.triggered', label: '预警触发', channels: ['in_app', 'wecom_bot'], minRole: 'viewer' },
  { type: 'task.failed', label: '任务失败', channels: ['in_app'], minRole: 'trader' },
  { type: 'review.daily', label: '每日复盘', channels: ['in_app', 'wecom_webhook'], minRole: 'viewer' },
  { type: 'system.data_source_down', label: '数据源异常', channels: ['in_app', 'wecom_webhook'], minRole: 'viewer' },
]

const EVENT_LABELS: Record<string, string> = Object.fromEntries(
  EVENT_DEFS.map((d) => [d.type, d.label]),
)
const CHANNEL_LABELS: Record<string, string> = Object.fromEntries(
  CHANNEL_OPTIONS.map((c) => [c.value, c.label]),
)

function eventLabel(type: string | null): string {
  if (!type) return '—'
  return EVENT_LABELS[type] || type
}
function channelLabel(name: string): string {
  return CHANNEL_LABELS[name] || name
}

// ---- 渠道状态 ----
const channels = ref<NotifyChannel[]>([])
const channelsLoading = ref(false)
const testingChannel = ref('')
const testResult = ref<{ channel: string; ok: boolean; error: string | null; latency_ms: number } | null>(
  null,
)

const channelOptions = computed(() =>
  channels.value.length
    ? channels.value.map((c) => ({ value: c.name, label: channelLabel(c.name) }))
    : CHANNEL_OPTIONS,
)

async function loadChannels() {
  channelsLoading.value = true
  try {
    channels.value = await notifyApi.getChannels()
  } catch {
    // 错误提示由 client 拦截器按后端 detail 展示
  } finally {
    channelsLoading.value = false
  }
}

async function onTestChannel(name: string) {
  testingChannel.value = name
  try {
    const res = await notifyApi.testChannel(name)
    testResult.value = { channel: name, ok: res.ok, error: res.error, latency_ms: res.latency_ms }
  } catch {
    testResult.value = {
      channel: name,
      ok: false,
      error: '测试请求失败',
      latency_ms: 0,
    }
  } finally {
    testingChannel.value = ''
  }
}

// ---- 路由表 ----
const routes = ref<NotifyRoute[]>([])
const routesLoading = ref(false)
const savingType = ref('')
/** 读取失败时列表是种子默认值；此时禁止保存，直到一次成功读取 */
const routesLoadFailed = ref(false)

function mergeRoutes(server: NotifyRoute[]): NotifyRoute[] {
  const map = new Map(server.map((r) => [r.event_type, r]))
  return EVENT_DEFS.map((def) => {
    const row = map.get(def.type)
    if (row) return { ...row, channels: [...(row.channels || [])] }
    return {
      event_type: def.type,
      channels: [...def.channels],
      min_role: def.minRole,
      enabled: true,
      created_at: null,
    }
  })
}

async function loadRoutes() {
  routesLoading.value = true
  try {
    routes.value = mergeRoutes(await notifyApi.getRoutes())
    routesLoadFailed.value = false
  } catch {
    // 读失败时仍展示种子默认值，避免空表；但必须标明非服务器配置并锁住保存
    routes.value = mergeRoutes([])
    routesLoadFailed.value = true
  } finally {
    routesLoading.value = false
  }
}

async function onSaveRoute(row: NotifyRoute) {
  savingType.value = row.event_type
  try {
    await notifyApi.updateRoute(row.event_type, {
      channels: row.channels,
      min_role: row.min_role,
      enabled: row.enabled,
    })
    ElMessage.success(`已保存「${eventLabel(row.event_type)}」路由`)
    await loadRoutes()
  } catch {
    // 无 PG 503 / 422 等错误提示由 client 拦截器展示
  } finally {
    savingType.value = ''
  }
}

// ---- 投递记录 ----
const deliveries = ref<NotifyDelivery[]>([])
const deliveriesLoading = ref(false)
const deliveryStatus = ref('')

async function loadDeliveries() {
  deliveriesLoading.value = true
  try {
    deliveries.value = await notifyApi.getDeliveries({
      status: deliveryStatus.value || undefined,
      limit: 100,
    })
  } catch {
    deliveries.value = []
  } finally {
    deliveriesLoading.value = false
  }
}

// ---- 展示辅助 ----
/** 已知状态集合；未知状态原样展示，不套状态徽章样式 */
function isKnownStatus(status: string): boolean {
  return STATUS_OPTIONS.some((s) => s.value === status)
}
function statusLabel(status: string): string {
  return STATUS_OPTIONS.find((s) => s.value === status)?.label || status || '—'
}
function statusBadgeClass(status: string): string {
  if (status === 'ok') return 'badge--success'
  if (status === 'failed' || status === 'error') return 'badge--rise'
  return 'badge--default'
}
function fmtDateTime(ts: number | null): string {
  if (ts == null) return '—'
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}
function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…` : text
}

onMounted(() => {
  loadChannels()
  loadRoutes()
  loadDeliveries()
})
</script>

<style scoped>
.notify-panel {
  display: flex;
  flex-direction: column;
  gap: var(--sp-xl);
  padding-top: var(--sp-md);
}

.nr-section {
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
}

.nr-section__head {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
  min-height: 28px;
}

.nr-section__title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.nr-section__hint {
  font-size: 12px;
  color: var(--text-disabled);
}

.nr-section__head .spacer,
.test-result .spacer {
  flex: 1;
}

/* 读取失败告警（此刻表格为种子默认值，保存已禁用） */
.load-warning {
  font-size: 12px;
  color: var(--warning);
  background: var(--warning-dim);
  border: 1px solid var(--warning);
  border-radius: var(--r-md);
  padding: var(--sp-sm) var(--sp-md);
  line-height: 1.5;
}

/* 渠道状态条 */
.channel-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-sm) var(--sp-xl);
  padding: var(--sp-md) var(--sp-lg);
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
  background: var(--bg-surface);
  min-height: 56px;
  align-items: center;
}

.channel-item {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
}

.channel-name {
  font-size: 13px;
  color: var(--text-primary);
}

/* 测试结果条 */
.test-result {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  border-radius: var(--r-md);
  padding: var(--sp-sm) var(--sp-md);
  line-height: 1.5;
}
.test-result.is-ok {
  color: var(--fall);
  background: var(--fall-dim);
  border: 1px solid var(--fall);
}
.test-result.is-fail {
  color: var(--rise);
  background: var(--rise-dim);
  border: 1px solid var(--rise);
}
.test-result__close {
  width: 14px;
  height: 14px;
  cursor: pointer;
  opacity: 0.7;
}
.test-result__close:hover {
  opacity: 1;
}

/* 事件单元格 */
.event-cell {
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}
.event-code {
  font-size: 11px;
  color: var(--text-disabled);
}

.mono {
  font-family: var(--font-mono);
}
.dim {
  color: var(--text-disabled);
}
.error-text {
  font-size: 12px;
  color: var(--rise);
  cursor: help;
}
</style>
