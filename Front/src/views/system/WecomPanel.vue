<template>
  <div class="wecom-panel">
    <!-- ================= 1. 连接状态 ================= -->
    <section class="wc-section">
      <div class="wc-section__head">
        <span class="wc-section__title">连接状态</span>
        <span class="spacer"></span>
        <el-button
          v-permission="'manage'"
          type="primary"
          size="small"
          :loading="reconnectPending"
          @click="onReconnect"
        >
          重新连接
        </el-button>
      </div>

      <div v-loading="statusLoading" class="status-card">
        <template v-if="status">
          <div class="status-main">
            <span class="badge" :class="botBadgeInfo.cls">{{ botBadgeInfo.label }}</span>
            <span class="status-hint">{{ statusHint }}</span>
          </div>
          <div class="status-grid">
            <div class="status-item">
              <span class="status-item__label">最近连接</span>
              <span class="status-item__value mono">{{ fmtDateTime(status.bot.last_connected_at) }}</span>
            </div>
            <div class="status-item">
              <span class="status-item__label">最近心跳</span>
              <span class="status-item__value mono">{{ fmtDateTime(status.bot.last_ping_at) }}</span>
            </div>
            <div class="status-item">
              <span class="status-item__label">最近收帧</span>
              <span class="status-item__value mono">{{ fmtDateTime(status.bot.last_frame_at) }}</span>
            </div>
            <div class="status-item">
              <span class="status-item__label">重连次数</span>
              <span class="status-item__value mono">{{ status.bot.reconnect_count }}</span>
            </div>
            <div class="status-item">
              <span class="status-item__label">推送任务</span>
              <span class="status-item__value mono">{{ status.push.tasks }} 个</span>
            </div>
            <div class="status-item">
              <span class="status-item__label">最近错误</span>
              <span class="status-item__value mono" :class="{ 'is-error': status.bot.last_error }">
                {{ status.bot.last_error ? fmtDateTime(status.bot.last_error) : '无' }}
              </span>
            </div>
          </div>
        </template>
        <EmptyState v-else description="暂无连接状态" />
      </div>
      <div v-if="statusError" class="inline-error">{{ statusError }}</div>
    </section>

    <!-- ================= 2. Agent 配置 ================= -->
    <section class="wc-section">
      <div class="wc-section__head">
        <span class="wc-section__title">Agent 配置</span>
        <span class="wc-section__hint">提示词留空 = 使用注册表默认；保存后即时生效</span>
      </div>
      <el-table
        v-loading="agentsLoading"
        :data="agents"
        row-key="key"
        stripe
        empty-text="暂无 Agent"
        style="width: 100%"
      >
        <el-table-column label="名称" prop="name" min-width="140" />
        <el-table-column label="key" prop="key" width="140" class-name="mono-col" />
        <el-table-column label="工具数" width="90" align="right">
          <template #default="{ row }">
            <span class="mono">{{ row.tools.length }}</span>
          </template>
        </el-table-column>
        <el-table-column label="启用" width="90">
          <template #default="{ row }">
            <el-switch
              v-model="row.enabled"
              :disabled="!canManage"
              @change="(v: boolean | string | number) => onToggleAgent(row, Boolean(v))"
            />
          </template>
        </el-table-column>
        <el-table-column label="操作" width="90" align="right">
          <template #default="{ row }">
            <el-button v-permission="'manage'" link type="primary" size="small" @click="openAgentEdit(row)">
              编辑
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <!-- ================= 3. 推送任务 ================= -->
    <section class="wc-section">
      <div class="wc-section__head">
        <span class="wc-section__title">推送任务</span>
        <span class="spacer"></span>
        <el-button v-permission="'manage'" type="primary" size="small" :icon="Plus" @click="openPushCreate">
          新建任务
        </el-button>
      </div>
      <el-table
        v-loading="pushLoading"
        :data="pushTasks"
        row-key="id"
        stripe
        empty-text="暂无推送任务"
        style="width: 100%"
      >
        <el-table-column label="名称" prop="name" min-width="140" />
        <el-table-column label="key" prop="key" width="140" class-name="mono-col" />
        <el-table-column label="时点" width="80" class-name="mono-col">
          <template #default="{ row }">{{ row.time }}</template>
        </el-table-column>
        <el-table-column label="交易日 only" width="110">
          <template #default="{ row }">
            <span class="badge" :class="row.trading_day_only ? 'badge--accent' : 'badge--default'">
              {{ row.trading_day_only ? '是' : '否' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="启用" width="80">
          <template #default="{ row }">
            <el-switch
              v-model="row.enabled"
              :disabled="!canManage"
              @change="(v: boolean | string | number) => onTogglePush(row, Boolean(v))"
            />
          </template>
        </el-table-column>
        <el-table-column label="上次运行" width="180">
          <template #default="{ row }">
            <span class="mono">{{ fmtDateTime(row.last_run_at) }}</span>
            <span v-if="row.last_status" class="badge push-status" :class="pushStatusInfo(row.last_status).cls">
              {{ pushStatusInfo(row.last_status).label }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="300" align="right">
          <template #default="{ row }">
            <el-button
              v-permission="'manage'"
              link
              type="primary"
              size="small"
              :loading="runningId === row.id"
              :disabled="runningId !== null && runningId !== row.id"
              @click="onRunPush(row)"
            >
              立即执行
            </el-button>
            <el-button link type="primary" size="small" @click="openPushLogs(row)">日志</el-button>
            <el-button v-permission="'manage'" link type="primary" size="small" @click="openPushEdit(row)">
              编辑
            </el-button>
            <el-button v-permission="'manage'" link type="danger" size="small" @click="onDeletePush(row)">
              删除
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <!-- ================= 4. 会话记录 ================= -->
    <section class="wc-section">
      <div class="wc-section__head">
        <span class="wc-section__title">会话记录</span>
        <span class="spacer"></span>
        <el-select
          v-model="sessionUser"
          size="small"
          placeholder="全部用户"
          class="session-user-select"
          @change="loadSessions"
        >
          <el-option
            v-for="opt in sessionUserOptions"
            :key="opt.value"
            :label="opt.label"
            :value="opt.value"
          />
        </el-select>
        <el-button size="small" @click="loadSessions">刷新</el-button>
      </div>

      <div class="session-layout">
        <el-table
          v-loading="sessionsLoading"
          :data="sessions"
          row-key="id"
          highlight-current-row
          stripe
          empty-text="暂无会话"
          max-height="360"
          class="session-table"
          @current-change="onSessionSelect"
        >
          <el-table-column label="会话" width="70" class-name="mono-col">
            <template #default="{ row }">#{{ row.id }}</template>
          </el-table-column>
          <el-table-column label="用户" width="70" class-name="mono-col">
            <template #default="{ row }">{{ row.user_id }}</template>
          </el-table-column>
          <el-table-column label="创建" min-width="140">
            <template #default="{ row }">
              <span class="mono">{{ fmtDateTime(row.created_at) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="最近活跃" min-width="140">
            <template #default="{ row }">
              <span class="mono">{{ fmtDateTime(row.last_active_at) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="90">
            <template #default="{ row }">
              <span class="badge" :class="sessionStatusInfo(row.status).cls">
                {{ sessionStatusInfo(row.status).label }}
              </span>
            </template>
          </el-table-column>
        </el-table>

        <div class="msg-pane">
          <div v-if="!selectedSessionId" class="msg-placeholder">
            <EmptyState description="选择左侧会话查看消息" />
          </div>
          <div v-else-if="messagesLoading" v-loading="true" class="msg-loading"></div>
          <div v-else-if="messages.length === 0" class="msg-placeholder">
            <EmptyState description="该会话暂无消息" />
          </div>
          <div v-else class="msg-stream">
            <div
              v-for="m in messages"
              :key="m.id"
              class="msg"
              :class="m.role === 'user' ? 'msg--user' : 'msg--assistant'"
            >
              <div class="msg__head">
                <span class="badge" :class="m.role === 'user' ? 'badge--info' : 'badge--accent'">
                  {{ m.role === 'user' ? '用户' : '助手' }}
                </span>
                <span v-if="m.agent" class="badge badge--default">{{ m.agent }}</span>
                <span v-if="m.role !== 'user'" class="badge" :class="msgStatusInfo(m.status).cls">
                  {{ msgStatusInfo(m.status).label }}
                </span>
                <span v-if="m.latency_ms != null" class="msg__meta mono">{{ m.latency_ms }} ms</span>
                <span class="spacer"></span>
                <span class="msg__time mono">{{ fmtDateTime(m.created_at) }}</span>
              </div>
              <pre class="msg__content">{{ m.content }}</pre>
              <div v-if="m.error" class="msg__error">{{ m.error }}</div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- ================= 5. 设置 ================= -->
    <section class="wc-section">
      <div class="wc-section__head">
        <span class="wc-section__title">设置</span>
        <span class="wc-section__hint">保存后对后续问答即时生效</span>
      </div>

      <el-form v-loading="settingsLoading" label-position="top" class="settings-form" @submit.prevent>
        <div class="settings-grid">
          <el-form-item label="默认角色（自动建档用户）">
            <el-select v-model="settingsForm.default_role" style="width: 100%">
              <el-option label="viewer（普通）" value="viewer" />
              <el-option label="trader（交易员）" value="trader" />
              <el-option label="admin（管理员）" value="admin" />
            </el-select>
          </el-form-item>
          <el-form-item label="路由模式 router_mode">
            <el-select v-model="settingsForm.router_mode" style="width: 100%">
              <el-option label="tools（工具调用）" value="tools" />
              <el-option label="json（JSON 输出）" value="json" />
            </el-select>
          </el-form-item>
          <el-form-item label="路由置信度下限 router_confidence_min">
            <el-input-number
              :model-value="settingsForm.router_confidence_min"
              :min="0"
              :max="1"
              :step="0.05"
              :precision="2"
              controls-position="right"
              style="width: 100%"
              @update:model-value="(v: number | undefined) => (settingsForm.router_confidence_min = v ?? 0)"
            />
          </el-form-item>
          <el-form-item label="上下文轮数 max_history_turns">
            <el-input-number
              :model-value="settingsForm.max_history_turns"
              :min="1"
              :max="100"
              :step="1"
              :precision="0"
              controls-position="right"
              style="width: 100%"
              @update:model-value="(v: number | undefined) => (settingsForm.max_history_turns = v ?? 1)"
            />
          </el-form-item>
        </div>

        <div class="settings-subtitle">按角色限流与超时（勾选「不限」= null）</div>
        <el-table :data="limitRows" size="small" border style="width: 100%">
          <el-table-column label="角色" width="180">
            <template #default="{ row }">{{ row.label }}</template>
          </el-table-column>
          <el-table-column label="每分钟上限 per_minute">
            <template #default="{ row }">
              <div class="limit-cell">
                <el-checkbox
                  :model-value="row.unlimited.per_minute"
                  @change="(v: boolean | string | number) => setUnlimited(row, 'per_minute', Boolean(v))"
                >
                  不限
                </el-checkbox>
                <el-input-number
                  :model-value="row.per_minute"
                  :min="1"
                  :step="1"
                  :precision="0"
                  controls-position="right"
                  size="small"
                  :disabled="row.unlimited.per_minute"
                  class="limit-input"
                  @update:model-value="(v: number | undefined) => updateLimit(row, 'per_minute', v)"
                />
              </div>
            </template>
          </el-table-column>
          <el-table-column label="每日上限 per_day">
            <template #default="{ row }">
              <div class="limit-cell">
                <el-checkbox
                  :model-value="row.unlimited.per_day"
                  @change="(v: boolean | string | number) => setUnlimited(row, 'per_day', Boolean(v))"
                >
                  不限
                </el-checkbox>
                <el-input-number
                  :model-value="row.per_day"
                  :min="1"
                  :step="1"
                  :precision="0"
                  controls-position="right"
                  size="small"
                  :disabled="row.unlimited.per_day"
                  class="limit-input"
                  @update:model-value="(v: number | undefined) => updateLimit(row, 'per_day', v)"
                />
              </div>
            </template>
          </el-table-column>
          <el-table-column label="LLM 超时（秒） llm_timeout">
            <template #default="{ row }">
              <div class="limit-cell">
                <el-checkbox
                  :model-value="row.unlimited.llm_timeout"
                  @change="(v: boolean | string | number) => setUnlimited(row, 'llm_timeout', Boolean(v))"
                >
                  不限
                </el-checkbox>
                <el-input-number
                  :model-value="row.llm_timeout"
                  :min="1"
                  :step="10"
                  :precision="0"
                  controls-position="right"
                  size="small"
                  :disabled="row.unlimited.llm_timeout"
                  class="limit-input"
                  @update:model-value="(v: number | undefined) => updateLimit(row, 'llm_timeout', v)"
                />
              </div>
            </template>
          </el-table-column>
        </el-table>

        <div v-if="settingsError" class="inline-error">{{ settingsError }}</div>
        <div class="settings-actions">
          <el-button v-permission="'manage'" type="primary" :loading="settingsSaving" @click="onSaveSettings">
            保存设置
          </el-button>
          <el-button size="small" @click="loadSettings">重置</el-button>
        </div>
      </el-form>
    </section>

    <!-- ================= 6. 身份绑定 ================= -->
    <section class="wc-section">
      <div class="wc-section__head">
        <span class="wc-section__title">身份绑定</span>
        <span class="spacer"></span>
        <el-button v-permission="'manage'" type="primary" size="small" :icon="Plus" @click="openBindDialog">
          绑定到已有用户
        </el-button>
      </div>
      <el-table
        v-loading="identitiesLoading"
        :data="identities"
        row-key="user_id"
        stripe
        empty-text="暂无企微身份绑定"
        style="width: 100%"
      >
        <el-table-column label="企微 userid" prop="wecom_userid" min-width="150" class-name="mono-col" />
        <el-table-column label="显示名" min-width="120">
          <template #default="{ row }">{{ row.display_name || '—' }}</template>
        </el-table-column>
        <el-table-column label="绑定用户" min-width="160">
          <template #default="{ row }">
            <span class="mono">{{ row.username }}</span>
            <span v-if="row.nickname" class="identity-nick">{{ row.nickname }}</span>
            <span v-if="!row.enabled" class="badge badge--disabled">账号已停用</span>
          </template>
        </el-table-column>
        <el-table-column label="角色" width="100">
          <template #default="{ row }">
            <span class="badge" :class="roleBadge(row.role)">{{ row.role }}</span>
          </template>
        </el-table-column>
        <el-table-column label="最近活跃" width="170">
          <template #default="{ row }">
            <span class="mono">{{ fmtDateTime(row.last_seen_at) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="封禁" width="80">
          <template #default="{ row }">
            <el-switch
              v-model="row.blocked"
              :disabled="!canManage"
              @change="(v: boolean | string | number) => onToggleBlocked(row, Boolean(v))"
            />
          </template>
        </el-table-column>
        <el-table-column label="操作" width="90" align="right">
          <template #default="{ row }">
            <el-button v-permission="'manage'" link type="danger" size="small" @click="onUnbind(row)">
              解绑
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <!-- ================= Agent 提示词编辑 ================= -->
    <el-dialog
      v-model="agentDialogVisible"
      :title="`Agent 配置 · ${editingAgent?.name || ''}`"
      width="640px"
      :close-on-click-modal="false"
      append-to-body
    >
      <template v-if="editingAgent">
        <div class="agent-meta">
          <div class="agent-meta__row">
            <span class="agent-meta__label">key</span>
            <span class="mono">{{ editingAgent.key }}</span>
          </div>
          <div class="agent-meta__row">
            <span class="agent-meta__label">最低角色</span>
            <span class="badge" :class="roleBadge(editingAgent.min_role)">{{ editingAgent.min_role }}</span>
          </div>
          <div class="agent-meta__row">
            <span class="agent-meta__label">可用工具</span>
            <span class="agent-meta__tags">
              <span v-for="t in editingAgent.tools" :key="t" class="badge badge--default">{{ t }}</span>
              <span v-if="editingAgent.tools.length === 0" class="text-disabled">无</span>
            </span>
          </div>
        </div>

        <el-form label-position="top" @submit.prevent>
          <el-form-item label="系统提示词 system_prompt">
            <el-input
              v-model="agentForm.system_prompt"
              type="textarea"
              :rows="10"
              placeholder="留空 = 使用注册表默认提示词"
            />
          </el-form-item>
        </el-form>
        <div class="dialog-hint text-disabled">
          留空保存将回退到注册表默认提示词：{{ truncate(editingAgent.default_prompt, 120) || '（无）' }}
        </div>
      </template>
      <template #footer>
        <el-button size="small" @click="useDefaultAgentPrompt">使用注册表默认</el-button>
        <el-button @click="agentDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="agentSaving" @click="onSaveAgent">保存</el-button>
      </template>
    </el-dialog>

    <!-- ================= 推送任务新建/编辑 ================= -->
    <el-dialog
      v-model="pushDialogVisible"
      :title="editingPush ? '编辑推送任务' : '新建推送任务'"
      width="520px"
      :close-on-click-modal="false"
      append-to-body
    >
      <el-form ref="pushFormRef" :model="pushForm" :rules="pushRules" label-position="top" @submit.prevent>
        <el-form-item label="任务 key" prop="key">
          <el-input
            v-model="pushForm.key"
            :disabled="!!editingPush"
            placeholder="如 market_open（唯一标识，创建后不可改）"
            class="mono-input"
          />
        </el-form-item>
        <el-form-item label="名称" prop="name">
          <el-input v-model="pushForm.name" placeholder="如 开盘速览" />
        </el-form-item>
        <el-form-item label="推送时点（HH:MM）" prop="time">
          <el-input v-model="pushForm.time" placeholder="09:26" class="mono-input" />
        </el-form-item>
        <el-form-item label="仅交易日推送">
          <el-switch v-model="pushForm.trading_day_only" />
        </el-form-item>
        <el-form-item label="启用">
          <el-switch v-model="pushForm.enabled" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="pushDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="pushSaving" @click="onSavePush">保存</el-button>
      </template>
    </el-dialog>

    <!-- ================= 推送日志抽屉 ================= -->
    <el-drawer
      v-model="logDrawerVisible"
      :title="`推送日志 · ${logTask?.name || ''}`"
      size="720px"
      append-to-body
    >
      <el-table
        v-loading="logsLoading"
        :data="pushLogs"
        row-key="id"
        size="small"
        stripe
        empty-text="暂无推送日志"
        style="width: 100%"
      >
        <el-table-column type="expand">
          <template #default="{ row }">
            <pre class="log-content">{{ row.content || '（无内容）' }}</pre>
          </template>
        </el-table-column>
        <el-table-column label="时间" width="170">
          <template #default="{ row }">
            <span class="mono">{{ fmtDateTime(row.created_at) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="日期" prop="task_date" width="110" class-name="mono-col" />
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <span class="badge" :class="pushStatusInfo(row.status).cls">
              {{ pushStatusInfo(row.status).label }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="说明" min-width="220">
          <template #default="{ row }">
            <span class="log-detail">{{ row.detail || '—' }}</span>
          </template>
        </el-table-column>
      </el-table>
      <div class="drawer-hint text-disabled">展开行查看推送内容（最近 10 条）</div>
    </el-drawer>

    <!-- ================= 绑定身份对话框 ================= -->
    <el-dialog
      v-model="bindDialogVisible"
      title="绑定到已有用户"
      width="480px"
      :close-on-click-modal="false"
      append-to-body
    >
      <el-form ref="bindFormRef" :model="bindForm" :rules="bindRules" label-position="top" @submit.prevent>
        <el-form-item label="企微 userid" prop="wecom_userid">
          <el-input v-model="bindForm.wecom_userid" placeholder="企微通讯录中的 userid" class="mono-input" />
        </el-form-item>
        <el-form-item label="绑定用户" prop="user_id">
          <el-select
            v-model="bindForm.user_id"
            filterable
            placeholder="选择 app_user"
            style="width: 100%"
            :loading="appUsersLoading"
          >
            <el-option
              v-for="u in appUsers"
              :key="u.id"
              :label="`${u.username} · ${u.nickname}（${u.role_name}）`"
              :value="u.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="显示名（可选）">
          <el-input v-model="bindForm.display_name" placeholder="企微侧显示名" />
        </el-form-item>
      </el-form>
      <div class="dialog-hint text-disabled">
        若该 userid 之前绑定在自动建档用户（wecom_ 前缀）上，会话与消息将迁移到目标用户。
      </div>
      <template #footer>
        <el-button @click="bindDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="bindSaving" @click="onBind">绑定</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
/**
 * WecomPanel.vue — 后台「企业微信」管理面板（design §11.2）
 *
 * 六个区块：连接状态 / Agent 配置 / 推送任务 / 会话记录 / 设置 / 身份绑定。
 * 读接口 menu:system，写接口 manage；仅在 manage 权限下由 SystemView 挂载。
 */
import { ref, reactive, computed, onMounted } from 'vue'
import { Plus } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import EmptyState from '@/components/ui/EmptyState.vue'
import * as wecomApi from '@/api/modules/wecom'
import * as systemApi from '@/api/modules/system'
import { useAuthStore } from '@/stores/auth'
import type {
  WecomStatus,
  WecomAgent,
  WecomPushTask,
  WecomPushLog,
  WecomPushTaskInput,
  WecomSession,
  WecomMessage,
  WecomIdentity,
  WecomRoleLimit,
} from '@/api/modules/wecom'
import type { User } from '@/api/types'

const auth = useAuthStore()
const canManage = computed(() => auth.hasPerm('manage'))

// ---------------------------------------------------------------------------
// 工具
// ---------------------------------------------------------------------------
interface BadgeInfo {
  label: string
  cls: string
}

const BOT_STATES: Record<string, BadgeInfo> = {
  unconfigured: { label: '未配置', cls: 'badge--disabled' },
  connecting: { label: '连接中', cls: 'badge--warning' },
  online: { label: '在线', cls: 'badge--success' },
  offline: { label: '离线', cls: 'badge--rise' },
  disabled: { label: '已禁用', cls: 'badge--disabled' },
}

const PUSH_STATUS: Record<string, BadgeInfo> = {
  ok: { label: '成功', cls: 'badge--success' },
  sent: { label: '已发送', cls: 'badge--success' },
  skipped: { label: '跳过', cls: 'badge--warning' },
  error: { label: '失败', cls: 'badge--rise' },
}

const MSG_STATUS: Record<string, BadgeInfo> = {
  ok: { label: '正常', cls: 'badge--success' },
  error: { label: '失败', cls: 'badge--rise' },
  timeout: { label: '超时', cls: 'badge--warning' },
  rate_limited: { label: '限流', cls: 'badge--warning' },
}

const SESSION_STATUS: Record<string, BadgeInfo> = {
  open: { label: '进行中', cls: 'badge--accent' },
  closed: { label: '已结束', cls: 'badge--default' },
}

function pushStatusInfo(status: string | null | undefined): BadgeInfo {
  return PUSH_STATUS[status || ''] ?? { label: status || '未知', cls: 'badge--default' }
}
function msgStatusInfo(status: string | null | undefined): BadgeInfo {
  return MSG_STATUS[status || ''] ?? { label: status || '未知', cls: 'badge--default' }
}
function sessionStatusInfo(status: string | null | undefined): BadgeInfo {
  return SESSION_STATUS[status || ''] ?? { label: status || '未知', cls: 'badge--default' }
}
function roleBadge(role: string): string {
  if (role === 'admin') return 'badge--accent'
  if (role === 'trader') return 'badge--info'
  return 'badge--default'
}

/** 后端 detail 文案（client 拦截器也会提示，这里用于区内联展示） */
function errDetail(e: unknown, fallback: string): string {
  const data = (e as { response?: { data?: { detail?: unknown; message?: unknown } } }).response?.data
  const detail = data?.detail
  if (typeof detail === 'string' && detail.trim()) return detail
  if (detail && typeof detail === 'object') {
    const inner = (detail as { message?: unknown }).message
    if (typeof inner === 'string' && inner.trim()) return inner
  }
  if (typeof data?.message === 'string' && data.message.trim()) return data.message
  return fallback
}

function fmtDateTime(ts: number | null | undefined): string {
  if (!ts) return '—'
  const d = new Date(ts)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

function truncate(text: string, len: number): string {
  if (!text) return ''
  return text.length > len ? `${text.slice(0, len)}…` : text
}

// ---------------------------------------------------------------------------
// 1. 连接状态
// ---------------------------------------------------------------------------
const status = ref<WecomStatus | null>(null)
const statusLoading = ref(false)
const statusError = ref('')
const reconnectPending = ref(false)

const botBadgeInfo = computed<BadgeInfo>(() => {
  const state = status.value?.bot.state || 'unconfigured'
  return BOT_STATES[state] ?? { label: state, cls: 'badge--default' }
})

const statusHint = computed(() => {
  const state = status.value?.bot.state
  if (state === 'online') return '长连接正常，消息可正常收发'
  if (state === 'connecting') return '正在建立长连接…'
  if (state === 'offline') return '长连接已断开，SDK 自动重连中'
  if (state === 'disabled') return '机器人已按配置禁用（WECOM_BOT_ENABLED=false）'
  if (state === 'unconfigured') return '缺少 WECOM_BOT_ID / WECOM_BOT_SECRET 配置'
  return ''
})

async function loadStatus() {
  statusLoading.value = true
  statusError.value = ''
  try {
    status.value = await wecomApi.getStatus()
  } catch (e) {
    statusError.value = errDetail(e, '获取连接状态失败')
  } finally {
    statusLoading.value = false
  }
}

async function onReconnect() {
  reconnectPending.value = true
  statusError.value = ''
  try {
    await wecomApi.reconnect()
    ElMessage.success('已触发重新连接')
    await loadStatus()
  } catch (e) {
    const detail = errDetail(e, '重新连接失败')
    statusError.value =
      detail === 'bot not configured' ? '机器人未配置（缺少 WECOM_BOT_* 配置）' : detail
  } finally {
    reconnectPending.value = false
  }
}

// ---------------------------------------------------------------------------
// 2. Agent 配置
// ---------------------------------------------------------------------------
const agents = ref<WecomAgent[]>([])
const agentsLoading = ref(false)
const agentDialogVisible = ref(false)
const editingAgent = ref<WecomAgent | null>(null)
const agentForm = reactive({ system_prompt: '' })
const agentSaving = ref(false)

async function loadAgents() {
  agentsLoading.value = true
  try {
    agents.value = await wecomApi.getAgents()
  } catch {
    // 错误提示由 client 拦截器按后端 detail 展示
  } finally {
    agentsLoading.value = false
  }
}

function openAgentEdit(agent: WecomAgent) {
  editingAgent.value = agent
  // 预填：DB 覆盖提示词优先，否则用注册表默认
  agentForm.system_prompt = agent.system_prompt || agent.default_prompt
  agentDialogVisible.value = true
}

function useDefaultAgentPrompt() {
  agentForm.system_prompt = ''
}

async function onSaveAgent() {
  if (!editingAgent.value) return
  agentSaving.value = true
  try {
    await wecomApi.updateAgent(editingAgent.value.key, { system_prompt: agentForm.system_prompt.trim() })
    ElMessage.success('Agent 配置已保存')
    agentDialogVisible.value = false
    await loadAgents()
  } catch {
    // handled
  } finally {
    agentSaving.value = false
  }
}

async function onToggleAgent(row: WecomAgent, enabled: boolean) {
  try {
    await wecomApi.updateAgent(row.key, { enabled })
    ElMessage.success(enabled ? '已启用' : '已停用')
  } catch {
    row.enabled = !enabled
  }
}

// ---------------------------------------------------------------------------
// 3. 推送任务
// ---------------------------------------------------------------------------
const pushTasks = ref<WecomPushTask[]>([])
const pushLoading = ref(false)
const runningId = ref<number | null>(null)

const pushDialogVisible = ref(false)
const editingPush = ref<WecomPushTask | null>(null)
const pushFormRef = ref<FormInstance>()
const pushSaving = ref(false)
const pushForm = reactive({
  key: '',
  name: '',
  time: '09:30',
  trading_day_only: true,
  enabled: true,
})

const pushRules: FormRules = {
  key: [{ required: true, message: '请输入任务 key', trigger: 'blur' }],
  name: [{ required: true, message: '请输入任务名称', trigger: 'blur' }],
  time: [
    {
      // 先 trim 再校验，避免纯空白绕过 required、后端返回不可读的 422 数组
      validator: (_rule: unknown, value: string, callback: (error?: Error) => void) => {
        const v = String(value ?? '').trim()
        if (!v) {
          callback(new Error('请输入推送时点'))
          return
        }
        if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(v)) {
          callback(new Error('时点需为 HH:MM（00:00–23:59）'))
          return
        }
        callback()
      },
      trigger: 'blur',
    },
  ],
}

const logDrawerVisible = ref(false)
const logTask = ref<WecomPushTask | null>(null)
const pushLogs = ref<WecomPushLog[]>([])
const logsLoading = ref(false)

async function loadPushTasks() {
  pushLoading.value = true
  try {
    pushTasks.value = await wecomApi.getPushTasks()
  } catch {
    // handled
  } finally {
    pushLoading.value = false
  }
}

function resetPushForm() {
  Object.assign(pushForm, {
    key: '',
    name: '',
    time: '09:30',
    trading_day_only: true,
    enabled: true,
  })
}

function openPushCreate() {
  editingPush.value = null
  resetPushForm()
  pushDialogVisible.value = true
}

function openPushEdit(row: WecomPushTask) {
  editingPush.value = row
  Object.assign(pushForm, {
    key: row.key,
    name: row.name,
    time: row.time,
    trading_day_only: row.trading_day_only,
    enabled: row.enabled,
  })
  pushDialogVisible.value = true
}

async function onSavePush() {
  if (!pushFormRef.value) return
  try {
    await pushFormRef.value.validate()
  } catch {
    return
  }
  pushSaving.value = true
  try {
    const input: WecomPushTaskInput = {
      key: pushForm.key.trim(),
      name: pushForm.name.trim(),
      time: pushForm.time.trim(),
      trading_day_only: pushForm.trading_day_only,
      enabled: pushForm.enabled,
      params: editingPush.value?.params ?? {},
    }
    await wecomApi.upsertPushTask(input, editingPush.value?.id)
    ElMessage.success(editingPush.value ? '任务已更新' : '任务已创建')
    pushDialogVisible.value = false
    await loadPushTasks()
  } catch {
    // handled
  } finally {
    pushSaving.value = false
  }
}

async function onTogglePush(row: WecomPushTask, enabled: boolean) {
  try {
    await wecomApi.upsertPushTask(
      {
        key: row.key,
        name: row.name,
        time: row.time,
        trading_day_only: row.trading_day_only,
        params: row.params ?? {},
        enabled,
      },
      row.id,
    )
    ElMessage.success(enabled ? '已启用' : '已停用')
    await loadPushTasks()
  } catch {
    row.enabled = !enabled
  }
}

async function onRunPush(row: WecomPushTask) {
  runningId.value = row.id
  try {
    const res = await wecomApi.runPushTask(row.id)
    if (res.status === 'error') {
      ElMessage.error(`执行失败：${res.detail}`)
    } else if (res.status === 'skipped') {
      ElMessage.warning(`已跳过：${res.detail}`)
    } else {
      ElMessage.success(`已发送：${res.detail}`)
    }
    await loadPushTasks()
  } catch {
    // handled
  } finally {
    runningId.value = null
  }
}

async function openPushLogs(row: WecomPushTask) {
  logTask.value = row
  pushLogs.value = []
  logDrawerVisible.value = true
  logsLoading.value = true
  try {
    pushLogs.value = await wecomApi.getPushTaskLogs(row.id, 10)
  } catch {
    // handled
  } finally {
    logsLoading.value = false
  }
}

async function onDeletePush(row: WecomPushTask) {
  try {
    await ElMessageBox.confirm(`确定删除推送任务「${row.name}」？其日志会一并删除。`, '删除确认', {
      type: 'warning',
      confirmButtonText: '删除',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  try {
    await wecomApi.deletePushTask(row.id)
    ElMessage.success('已删除')
    await loadPushTasks()
  } catch {
    // handled
  }
}

// ---------------------------------------------------------------------------
// 4. 会话记录
// ---------------------------------------------------------------------------
const identities = ref<WecomIdentity[]>([])
const sessionUser = ref(0)
const sessions = ref<WecomSession[]>([])
const sessionsLoading = ref(false)
const selectedSessionId = ref<number | null>(null)
const messages = ref<WecomMessage[]>([])
const messagesLoading = ref(false)

const sessionUserOptions = computed(() => {
  const opts = [{ value: 0, label: '全部用户' }]
  for (const i of identities.value) {
    const name = i.display_name || i.nickname || i.wecom_userid
    opts.push({ value: i.user_id, label: `${i.username}（${name}）` })
  }
  return opts
})

async function loadIdentities() {
  identitiesLoading.value = true
  try {
    identities.value = await wecomApi.getIdentities()
  } catch {
    // handled
  } finally {
    identitiesLoading.value = false
  }
}

async function loadSessions() {
  sessionsLoading.value = true
  selectedSessionId.value = null
  // 使在途的消息请求失效，避免切换用户后旧响应回填
  messagesReqId += 1
  messagesLoading.value = false
  messages.value = []
  try {
    sessions.value = await wecomApi.getSessions({
      user_id: sessionUser.value || undefined,
      limit: 100,
    })
  } catch {
    // handled
  } finally {
    sessionsLoading.value = false
  }
}

// 消息请求代数：快速切换会话时只接受最后一次请求的响应
let messagesReqId = 0

async function onSessionSelect(row: WecomSession | null) {
  if (!row) return
  const reqId = ++messagesReqId
  selectedSessionId.value = row.id
  messages.value = []
  messagesLoading.value = true
  try {
    const data = await wecomApi.getSessionMessages(row.id)
    if (reqId !== messagesReqId) return
    messages.value = data
  } catch {
    // handled
  } finally {
    if (reqId === messagesReqId) messagesLoading.value = false
  }
}

// ---------------------------------------------------------------------------
// 5. 设置
// ---------------------------------------------------------------------------
type RoleKey = 'viewer' | 'trader' | 'admin'
type LimitField = 'per_minute' | 'per_day' | 'llm_timeout'

interface LimitRow extends WecomRoleLimit {
  role: RoleKey
  label: string
  /** 「不限」勾选态独立于值：null 值 + 未勾选 = 待填写（不静默回填默认值） */
  unlimited: Record<LimitField, boolean>
}

const LIMIT_FIELDS: LimitField[] = ['per_minute', 'per_day', 'llm_timeout']
const LIMIT_FIELD_LABELS: Record<LimitField, string> = {
  per_minute: '每分钟上限',
  per_day: '每日上限',
  llm_timeout: 'LLM 超时',
}

// 与后端 WebAPI/wecom/settings.py::DEFAULTS 对齐（admin 的 per_minute/per_day 默认即为 null）
const ROLE_DEFAULTS: Record<RoleKey, Required<WecomRoleLimit>> = {
  viewer: { per_minute: 6, per_day: 200, llm_timeout: 90 },
  trader: { per_minute: 12, per_day: 500, llm_timeout: 120 },
  admin: { per_minute: null, per_day: null, llm_timeout: 180 },
}

const settingsForm = reactive({
  default_role: 'viewer',
  router_mode: 'tools' as 'tools' | 'json',
  router_confidence_min: 0.6,
  max_history_turns: 8,
})

function makeLimitRow(role: RoleKey, label: string): LimitRow {
  const d = ROLE_DEFAULTS[role]
  return {
    role,
    label,
    ...d,
    unlimited: {
      per_minute: d.per_minute == null,
      per_day: d.per_day == null,
      llm_timeout: d.llm_timeout == null,
    },
  }
}

const limitRows = reactive<LimitRow[]>([
  makeLimitRow('viewer', 'viewer（普通用户）'),
  makeLimitRow('trader', 'trader（交易员）'),
  makeLimitRow('admin', 'admin（管理员）'),
])

const settingsLoading = ref(false)
const settingsSaving = ref(false)
const settingsError = ref('')

function updateLimit(row: LimitRow, field: LimitField, v: number | undefined) {
  row[field] = typeof v === 'number' && Number.isFinite(v) ? v : null
}

function setUnlimited(row: LimitRow, field: LimitField, unlimited: boolean) {
  row.unlimited[field] = unlimited
  if (unlimited) {
    row[field] = null
  } else {
    // 取消「不限」：仅用后端默认值回填；后端默认本身为 null 时保持空白，要求用户填写
    row[field] = ROLE_DEFAULTS[row.role][field]
  }
}

async function loadSettings() {
  settingsLoading.value = true
  settingsError.value = ''
  try {
    const s = await wecomApi.getSettings()
    settingsForm.default_role = s.default_role || 'viewer'
    settingsForm.router_mode = s.router_mode === 'json' ? 'json' : 'tools'
    settingsForm.router_confidence_min =
      typeof s.router_confidence_min === 'number' ? s.router_confidence_min : 0.6
    settingsForm.max_history_turns =
      typeof s.max_history_turns === 'number' ? s.max_history_turns : 8

    const pick = (key: string): WecomRoleLimit => {
      const raw = (s as unknown as Record<string, unknown>)[key]
      const obj = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
      const val = (k: LimitField): number | null => {
        const n = obj[k]
        return typeof n === 'number' && Number.isFinite(n) ? n : null
      }
      return { per_minute: val('per_minute'), per_day: val('per_day'), llm_timeout: val('llm_timeout') }
    }
    for (const row of limitRows) {
      const limit = pick(`limit.${row.role}`)
      Object.assign(row, limit)
      // null 值即「不限」；但管理员默认值本就是 null，勾选态据实回填
      row.unlimited = {
        per_minute: limit.per_minute == null,
        per_day: limit.per_day == null,
        llm_timeout: limit.llm_timeout == null,
      }
    }
  } catch (e) {
    settingsError.value = errDetail(e, '获取设置失败')
  } finally {
    settingsLoading.value = false
  }
}

async function onSaveSettings() {
  settingsError.value = ''
  // 未勾选「不限」却留空 = 用户还没填，阻止静默写 null
  const missing: string[] = []
  for (const row of limitRows) {
    for (const field of LIMIT_FIELDS) {
      if (!row.unlimited[field] && row[field] == null) {
        missing.push(`${row.label} · ${LIMIT_FIELD_LABELS[field]}`)
      }
    }
  }
  if (missing.length > 0) {
    settingsError.value = `请填数值或勾选「不限」：${missing.join('、')}`
    return
  }

  settingsSaving.value = true
  try {
    const limitOf = (row: LimitRow): WecomRoleLimit => ({
      per_minute: row.unlimited.per_minute ? null : row.per_minute,
      per_day: row.unlimited.per_day ? null : row.per_day,
      llm_timeout: row.unlimited.llm_timeout ? null : row.llm_timeout,
    })
    const payload = {
      default_role: settingsForm.default_role,
      router_mode: settingsForm.router_mode,
      router_confidence_min: settingsForm.router_confidence_min,
      max_history_turns: settingsForm.max_history_turns,
      'limit.viewer': limitOf(limitRows[0]),
      'limit.trader': limitOf(limitRows[1]),
      'limit.admin': limitOf(limitRows[2]),
    }
    const saved = await wecomApi.updateSettings(payload)
    settingsForm.default_role = saved.default_role || settingsForm.default_role
    settingsForm.router_mode = saved.router_mode === 'json' ? 'json' : settingsForm.router_mode
    ElMessage.success('设置已保存')
  } catch (e) {
    settingsError.value = errDetail(e, '保存设置失败')
  } finally {
    settingsSaving.value = false
  }
}

// ---------------------------------------------------------------------------
// 6. 身份绑定
// ---------------------------------------------------------------------------
const identitiesLoading = ref(false)
const bindDialogVisible = ref(false)
const bindFormRef = ref<FormInstance>()
const bindSaving = ref(false)
const appUsers = ref<User[]>([])
const appUsersLoading = ref(false)
const bindForm = reactive<{ wecom_userid: string; user_id: number | null; display_name: string }>({
  wecom_userid: '',
  user_id: null,
  display_name: '',
})

const bindRules: FormRules = {
  wecom_userid: [
    {
      // 纯空白不允许提交（后端返回校验数组时前端提示不可读）
      validator: (_rule: unknown, value: string, callback: (error?: Error) => void) => {
        if (!String(value ?? '').trim()) {
          callback(new Error('请输入企微 userid'))
          return
        }
        callback()
      },
      trigger: 'blur',
    },
  ],
  user_id: [{ required: true, message: '请选择绑定用户', trigger: 'change' }],
}

async function loadAppUsers() {
  appUsersLoading.value = true
  try {
    appUsers.value = await systemApi.getUsers()
  } catch {
    appUsers.value = []
  } finally {
    appUsersLoading.value = false
  }
}

async function openBindDialog() {
  bindForm.wecom_userid = ''
  bindForm.user_id = null
  bindForm.display_name = ''
  bindDialogVisible.value = true
  if (appUsers.value.length === 0) await loadAppUsers()
}

async function onBind() {
  if (!bindFormRef.value) return
  try {
    await bindFormRef.value.validate()
  } catch {
    return
  }
  if (bindForm.user_id == null) return
  bindSaving.value = true
  try {
    await wecomApi.bindIdentity({
      wecom_userid: bindForm.wecom_userid.trim(),
      user_id: bindForm.user_id,
      display_name: bindForm.display_name.trim() || undefined,
    })
    ElMessage.success('绑定成功')
    bindDialogVisible.value = false
    await loadIdentities()
    await loadSessions()
  } catch {
    // handled
  } finally {
    bindSaving.value = false
  }
}

async function onToggleBlocked(row: WecomIdentity, blocked: boolean) {
  try {
    await wecomApi.setBlocked(row.user_id, blocked)
    ElMessage.success(blocked ? '已封禁' : '已解封')
  } catch {
    row.blocked = !blocked
  }
}

async function onUnbind(row: WecomIdentity) {
  try {
    await ElMessageBox.confirm(
      `确定解除「${row.wecom_userid}」与用户「${row.username}」的绑定？解除后用户仍可登录 Web。`,
      '解绑确认',
      { type: 'warning', confirmButtonText: '解绑', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await wecomApi.unbindIdentity(row.user_id)
    ElMessage.success('已解绑')
    await loadIdentities()
    await loadSessions()
  } catch {
    // handled
  }
}

// ---------------------------------------------------------------------------
// 初始化
// ---------------------------------------------------------------------------
onMounted(() => {
  loadStatus()
  loadAgents()
  loadPushTasks()
  loadIdentities()
  loadSessions()
  loadSettings()
})
</script>

<style scoped>
.wecom-panel {
  display: flex;
  flex-direction: column;
  gap: var(--sp-xl);
  padding-top: var(--sp-md);
}

.wc-section {
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
}

.wc-section__head {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
  min-height: 28px;
}

.wc-section__title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.wc-section__hint {
  font-size: 12px;
  color: var(--text-disabled);
}

.wc-section__head .spacer {
  flex: 1;
}

/* 连接状态 */
.status-card {
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
  background: var(--bg-surface);
  padding: var(--sp-md) var(--sp-lg);
  min-height: 72px;
}

.status-main {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
  margin-bottom: var(--sp-sm);
}

.status-hint {
  font-size: 12px;
  color: var(--text-secondary);
}

.status-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: var(--sp-sm) var(--sp-lg);
}

.status-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-sm);
  font-size: 12px;
  padding: 2px 0;
}

.status-item__label {
  color: var(--text-disabled);
}

.status-item__value {
  color: var(--text-secondary);
}

.status-item__value.is-error {
  color: var(--rise);
}

.inline-error {
  font-size: 12px;
  color: var(--rise);
  background: var(--rise-dim);
  border: 1px solid var(--rise);
  border-radius: var(--r-md);
  padding: var(--sp-sm) var(--sp-md);
  line-height: 1.5;
}

/* Agent */
.agent-meta {
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
  margin-bottom: var(--sp-md);
  font-size: 12px;
}

.agent-meta__row {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-md);
}

.agent-meta__label {
  width: 64px;
  flex-shrink: 0;
  color: var(--text-disabled);
}

.agent-meta__tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.dialog-hint {
  font-size: 12px;
  line-height: 1.5;
  margin-top: var(--sp-sm);
}

/* 推送 */
.push-status {
  margin-left: var(--sp-xs);
}

.log-content {
  margin: 0;
  padding: var(--sp-sm) var(--sp-lg);
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-secondary);
  background: var(--bg-surface-hover);
  border-radius: var(--r-sm);
  line-height: 1.6;
}

.log-detail {
  font-size: 12px;
  color: var(--text-secondary);
  word-break: break-word;
}

/* 会话 */
.session-user-select {
  width: 260px;
}

.session-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.2fr);
  gap: var(--sp-lg);
  align-items: start;
}

.session-table {
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
}

.msg-pane {
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
  background: var(--bg-surface);
  min-height: 240px;
  max-height: 360px;
  overflow-y: auto;
}

.msg-loading {
  min-height: 220px;
}

.msg-placeholder {
  padding: var(--sp-md);
}

.msg-stream {
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
  padding: var(--sp-md);
}

.msg {
  border-left: 2px solid var(--border-strong);
  padding: var(--sp-sm) var(--sp-md);
  border-radius: var(--r-sm);
  background: var(--bg-surface-hover);
}

.msg--user {
  border-left-color: var(--accent-base);
}

.msg--assistant {
  border-left-color: var(--accent-cyan);
}

.msg__head {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}

.msg__head .spacer {
  flex: 1;
}

.msg__meta,
.msg__time {
  font-size: 11px;
  color: var(--text-disabled);
}

.msg__content {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--font-ui);
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-primary);
}

.msg__error {
  margin-top: 6px;
  font-size: 12px;
  color: var(--rise);
}

/* 设置 */
.settings-form {
  display: flex;
  flex-direction: column;
  gap: var(--sp-sm);
}

.settings-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 0 var(--sp-lg);
}

.settings-subtitle {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  margin: var(--sp-sm) 0;
}

.limit-cell {
  display: flex;
  align-items: center;
  gap: var(--sp-sm);
}

.limit-input {
  width: 120px;
}

.settings-actions {
  display: flex;
  gap: var(--sp-sm);
  margin-top: var(--sp-md);
}

/* 身份绑定 */
.identity-nick {
  margin-left: 6px;
  font-size: 12px;
  color: var(--text-secondary);
}

.identity-nick + .badge {
  margin-left: 6px;
}

.mono-col {
  font-family: var(--font-mono);
}

.mono-input :deep(.el-input__inner) {
  font-family: var(--font-mono);
  font-size: 12px;
}

.text-disabled {
  color: var(--text-disabled);
}

@media (max-width: 1200px) {
  .session-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
