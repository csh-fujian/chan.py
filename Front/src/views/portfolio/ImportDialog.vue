<template>
  <el-dialog v-model="visibleRef" title="导入成交 CSV" width="640px" append-to-body>
    <p class="import-hint">
      表头固定为 <code>date,code,side,qty,price,fee,note</code>（逗号或制表符），
      可选第 8 列 <code>signal_event_id</code>；side 支持 buy/sell 或 买/卖；
      日期支持 YYYY-MM-DD / YYYY/MM/DD。任一行有误则整批不导入；
      成交会自动记现金流水。
    </p>

    <div class="import-toolbar">
      <el-upload
        :auto-upload="false"
        :show-file-list="false"
        accept=".csv,.txt,text/csv,text/plain"
        :on-change="onFileChange"
      >
        <el-button size="small">选择文件</el-button>
      </el-upload>
      <span v-if="fileName" class="file-name">{{ fileName }}</span>
      <span class="spacer"></span>
      <span class="line-count">{{ lineCount }} 行</span>
    </div>

    <el-input
      v-model="csv"
      type="textarea"
      :rows="8"
      placeholder="也可以直接粘贴 CSV 内容"
      class="csv-input"
    />

    <div v-if="result" class="result">
      <div class="result__summary">
        <span>通过校验 <b class="num">{{ result.valid }}</b> 行</span>
        <span>错误 <b class="num" :class="{ 'text-rise': result.errors.length }">{{ result.errors.length }}</b> 行</span>
        <span v-if="!result.dry_run">已导入 <b class="num">{{ result.imported }}</b> 行</span>
      </div>
      <div v-if="result.errors.length" class="error-list">
        <div v-for="(err, i) in result.errors" :key="i" class="error-item">
          <span class="error-line">第 {{ err.line }} 行</span>
          <span class="error-msg">{{ err.message }}</span>
        </div>
      </div>
      <div v-else class="result__ok">校验通过，可以导入。</div>
    </div>

    <template #footer>
      <el-button @click="visibleRef = false">取消</el-button>
      <el-button :loading="checking" :disabled="!canSubmit" @click="run(true)">
        预校验
      </el-button>
      <el-button
        type="primary"
        :loading="importing"
        :disabled="!canImport"
        @click="run(false)"
      >
        导入
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { importCsv } from '@/api/modules/portfolio'
import type { PortfolioImportResult } from '@/api/types'

const props = defineProps<{
  visible: boolean
  accountId: number | null
}>()
const emit = defineEmits<{
  'update:visible': [v: boolean]
  done: []
}>()

const visibleRef = ref(props.visible)
watch(() => props.visible, (v) => (visibleRef.value = v))
watch(visibleRef, (v) => emit('update:visible', v))

const csv = ref('')
const fileName = ref('')
const result = ref<PortfolioImportResult | null>(null)
const checking = ref(false)
const importing = ref(false)
// 同一次内容（文件/粘贴）复用同一 import_id：预校验后重试导入不会重复写库；
// 内容变化（重新选择文件或编辑文本）时生成新 id。
const importId = ref('')
let importIdContent = ''

function newImportId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`
}

const lineCount = computed(() => csv.value.split(/\r?\n/).filter((l) => l.trim()).length)
const canSubmit = computed(() => !!props.accountId && lineCount.value > 1)
// 预校验发现错误后禁止直接导入，直到内容被修改（避免重复无效请求）。
const canImport = computed(
  () => canSubmit.value && !(result.value && result.value.errors.length > 0),
)

watch(
  () => props.visible,
  (visible) => {
    if (visible) {
      csv.value = ''
      fileName.value = ''
      result.value = null
      checking.value = false
      importing.value = false
      importId.value = ''
      importIdContent = ''
    }
  },
)

watch(csv, (value) => {
  result.value = null
  if (value !== importIdContent) {
    importId.value = newImportId()
    importIdContent = value
  }
})

function decodeCsv(buffer: ArrayBuffer): string | null {
  // 先按严格 UTF-8 解码（非法字节立即抛错），失败再回退 GB18030（Excel 常见）。
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(buffer)
  } catch {
    try {
      return new TextDecoder('gb18030').decode(buffer)
    } catch {
      return null
    }
  }
}

function onFileChange(uploadFile: { name?: string; raw?: File }) {
  const file = uploadFile?.raw
  if (!file) return
  fileName.value = uploadFile.name || file.name
  const reader = new FileReader()
  reader.onload = () => {
    const text = decodeCsv(reader.result as ArrayBuffer)
    if (text == null) {
      ElMessage.error('无法识别文件编码（支持 UTF-8 / GB18030）')
      return
    }
    csv.value = text
    result.value = null
  }
  reader.onerror = () => ElMessage.error('读取文件失败')
  reader.readAsArrayBuffer(file)
}

async function run(dryRun: boolean) {
  if (!props.accountId || !canSubmit.value) return
  const network = dryRun ? checking : importing
  network.value = true
  try {
    const res = await importCsv(props.accountId, {
      csv: csv.value,
      dry_run: dryRun,
      import_id: importId.value || undefined,
    })
    result.value = res
    if (dryRun) {
      if (res.errors.length) {
        ElMessage.warning(`校验未通过：${res.errors.length} 行错误`)
      } else {
        ElMessage.success(`校验通过：${res.valid} 行`)
      }
      return
    }
    if (res.duplicate) {
      ElMessage.info('该内容已导入过，本次未重复写入')
      visibleRef.value = false
      emit('done')
      return
    }
    if (res.errors.length) {
      ElMessage.warning(`未导入：${res.errors.length} 行错误`)
      return
    }
    ElMessage.success(`已导入 ${res.imported} 行成交`)
    visibleRef.value = false
    emit('done')
  } catch {
    // 失败已由拦截器提示
  } finally {
    network.value = false
  }
}
</script>

<style scoped>
.import-hint {
  margin: 0 0 var(--sp-md);
  font-size: 12px;
  line-height: 1.7;
  color: var(--text-secondary);
}
.import-hint code {
  font-family: var(--font-mono);
  color: var(--text-primary);
}
.import-toolbar {
  display: flex;
  align-items: center;
  gap: var(--sp-md);
  margin-bottom: var(--sp-sm);
}
.file-name {
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  color: var(--text-secondary);
}
.line-count {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-disabled);
}
.csv-input :deep(textarea) {
  font-family: var(--font-mono);
  font-size: 12px;
}
.result {
  margin-top: var(--sp-md);
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
  padding: var(--sp-sm) var(--sp-md);
}
.result__summary {
  display: flex;
  gap: var(--sp-lg);
  font-size: 12px;
  color: var(--text-secondary);
}
.result__ok {
  margin-top: 6px;
  font-size: 12px;
  color: var(--fall);
}
.error-list {
  margin-top: var(--sp-sm);
  max-height: 180px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.error-item {
  display: flex;
  gap: var(--sp-md);
  font-size: 12px;
}
.error-line {
  flex-shrink: 0;
  font-family: var(--font-mono);
  color: var(--rise);
}
.error-msg {
  color: var(--text-secondary);
  word-break: break-all;
}
</style>
