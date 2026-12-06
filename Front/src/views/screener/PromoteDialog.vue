<template>
  <el-dialog v-model="visibleRef" title="推广选股结果" width="500px" append-to-body>
    <div class="promote-body" v-loading="loadingOptions">
      <!-- 目标：自选 / 监控 -->
      <div class="form-row">
        <label>目标</label>
        <el-radio-group v-model="target">
          <el-radio-button value="watchlist">加入自选</el-radio-button>
          <el-radio-button value="monitor">加入监控</el-radio-button>
        </el-radio-group>
      </div>

      <!-- 自选：文件夹必选 -->
      <div v-if="target === 'watchlist'" class="form-row">
        <label>文件夹</label>
        <el-select
          v-model="folderId"
          placeholder="选择自选文件夹"
          style="width: 100%"
          :no-data-text="'暂无文件夹，请先在自选页创建'"
        >
          <el-option v-for="f in folders" :key="f.id" :label="f.name" :value="f.id" />
        </el-select>
      </div>

      <!-- 监控：分组可选（未分组 = null） -->
      <div v-else class="form-row">
        <label>分组</label>
        <el-select v-model="groupId" placeholder="未分组" style="width: 100%">
          <el-option label="未分组" :value="null" />
          <el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id" />
        </el-select>
      </div>

      <p class="dialog-hint">
        {{
          target === 'watchlist'
            ? `将选中的 ${codes.length} 只股票加入自选文件夹（已存在则跳过）。`
            : `将选中的 ${codes.length} 只股票按最新日线收盘价加入监控（已监控或无行情则跳过）。`
        }}
      </p>

      <!-- 推广结果 -->
      <div v-if="result" class="promote-result">
        <span class="promote-result__item">已加入 <b>{{ result.added }}</b> 只</span>
        <span class="promote-result__item">跳过 <b>{{ result.skipped }}</b> 只</span>
        <span
          v-if="failedCount > 0"
          class="promote-result__item promote-result__item--error"
        >
          失败 <b>{{ failedCount }}</b> 只
        </span>
        <span v-if="result.skipped > 0" class="promote-result__hint">
          （重复、已在监控中或无行情）
        </span>
        <span v-if="failedCount > 0" class="promote-result__hint">
          （写入失败，可稍后重试）
        </span>
      </div>
    </div>
    <template #footer>
      <el-button @click="visibleRef = false">{{ result ? '关闭' : '取消' }}</el-button>
      <el-button
        v-if="!result"
        type="primary"
        :loading="submitting"
        :disabled="!canSubmit"
        @click="onSubmit"
      >
        确认加入
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { promoteRun } from '@/api/modules/screener'
import { getFolders, type WatchFolder } from '@/api/modules/watchlist'
import { getMonitorGroups, type MonitorGroup } from '@/api/modules/monitor'
import type {
  ScreenerPromoteBody,
  ScreenerPromoteResult,
  ScreenerPromoteTarget,
} from '@/api/types'

const props = defineProps<{
  visible: boolean
  runId: number | null
  target: ScreenerPromoteTarget
  codes: string[]
}>()
const emit = defineEmits<{
  'update:visible': [v: boolean]
  done: [result: ScreenerPromoteResult]
}>()

const visibleRef = ref(props.visible)
watch(() => props.visible, (v) => (visibleRef.value = v))
watch(visibleRef, (v) => emit('update:visible', v))

const target = ref<ScreenerPromoteTarget>(props.target)
const folders = ref<WatchFolder[]>([])
const groups = ref<MonitorGroup[]>([])
const folderId = ref<number | null>(null)
const groupId = ref<number | null>(null)

const loadingOptions = ref(false)
const submitting = ref(false)
const result = ref<ScreenerPromoteResult | null>(null)
const failedCount = computed(() => result.value?.failed?.length ?? 0)

const canSubmit = computed(() => {
  if (!props.runId || props.codes.length === 0) return false
  if (target.value === 'watchlist') return folderId.value != null
  return true
})

/** 打开时重置状态并加载目标列表 */
watch(
  () => props.visible,
  async (v) => {
    if (!v) return
    target.value = props.target
    result.value = null
    submitting.value = false
    folderId.value = null
    groupId.value = null
    loadingOptions.value = true
    try {
      const [folderList, groupList] = await Promise.all([
        getFolders().catch(() => [] as WatchFolder[]),
        getMonitorGroups().catch(() => [] as MonitorGroup[]),
      ])
      folders.value = folderList
      groups.value = groupList
      if (folderList.length > 0) folderId.value = folderList[0].id
    } finally {
      loadingOptions.value = false
    }
  },
  { immediate: true },
)

async function onSubmit() {
  if (!canSubmit.value || props.runId == null) return
  submitting.value = true
  try {
    const body: ScreenerPromoteBody = {
      target: target.value,
      codes: props.codes,
    }
    if (target.value === 'watchlist') {
      body.folder_id = folderId.value ?? undefined
    } else if (groupId.value != null) {
      body.group_id = groupId.value
    }
    const res = await promoteRun(props.runId, body)
    result.value = res
    const failed = res.failed?.length ?? 0
    if (failed > 0) {
      ElMessage.warning(
        `已加入 ${res.added} 只，跳过 ${res.skipped} 只，失败 ${failed} 只`,
      )
    } else {
      ElMessage.success(`已加入 ${res.added} 只，跳过 ${res.skipped} 只`)
    }
    emit('done', res)
  } catch {
    // 失败已由拦截器提示
  } finally {
    submitting.value = false
  }
}
</script>

<style scoped>
.form-row {
  display: flex;
  align-items: center;
  gap: var(--sp-md);
  margin-bottom: var(--sp-md);
}
.form-row > label {
  width: 56px;
  flex-shrink: 0;
  font-size: 13px;
  color: var(--text-secondary);
}
.form-row > .el-radio-group,
.form-row > .el-select {
  flex: 1;
  min-width: 0;
}
.dialog-hint {
  margin: 0 0 var(--sp-sm);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-disabled);
}
.promote-result {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-md);
  padding: var(--sp-md);
  border-radius: var(--r-md);
  background: var(--bg-surface-hover);
}
.promote-result__item {
  font-size: 13px;
  color: var(--text-primary);
}
.promote-result__item b {
  color: var(--accent-hover);
  font-family: var(--font-mono);
}
.promote-result__item--error,
.promote-result__item--error b {
  color: var(--rise);
}
.promote-result__hint {
  font-size: 12px;
  color: var(--text-disabled);
}
</style>
