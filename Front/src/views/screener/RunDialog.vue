<template>
  <el-dialog
    v-model="visibleRef"
    :title="strategy ? `运行策略 · ${strategy.name}` : '运行选股策略'"
    width="600px"
    append-to-body
  >
    <template v-if="strategy">
      <p class="strategy-desc">{{ strategy.description }}</p>
      <el-form label-width="120px" @submit.prevent>
        <!-- 参数项按后端 params_schema 动态渲染：
             int/float → el-input-number（min/max 约束）；
             bool → switch（default 为 null 时用「不限/是/否」下拉，保留 null 语义）；
             select → 下拉；multi → 多选（缺省空 = 不限） -->
        <el-form-item
          v-for="p in strategy.params_schema"
          :key="p.name"
          :label="p.label"
        >
          <template v-if="p.type === 'int' || p.type === 'float'">
            <el-input-number
              v-model="params[p.name]"
              :min="p.min"
              :max="p.max"
              :precision="p.type === 'float' ? 2 : 0"
              :step="p.type === 'float' ? 0.1 : 1"
              controls-position="right"
              style="width: 180px"
            />
            <span v-if="p.min !== undefined || p.max !== undefined" class="param-range num">
              {{ p.min ?? '-' }} ~ {{ p.max ?? '-' }}
            </span>
          </template>

          <el-switch
            v-else-if="p.type === 'bool' && typeof p.default === 'boolean'"
            v-model="params[p.name]"
            active-text="是"
            inactive-text="否"
          />

          <el-select
            v-else-if="p.type === 'bool'"
            v-model="params[p.name]"
            placeholder="不限"
            style="width: 180px"
          >
            <el-option label="不限" :value="null" />
            <el-option label="是" :value="true" />
            <el-option label="否" :value="false" />
          </el-select>

          <el-select
            v-else-if="p.type === 'select'"
            v-model="params[p.name]"
            placeholder="请选择"
            style="width: 220px"
          >
            <el-option
              v-for="opt in p.options || []"
              :key="opt.value"
              :label="opt.label"
              :value="opt.value"
            />
          </el-select>

          <el-select
            v-else-if="p.type === 'multi'"
            v-model="params[p.name]"
            multiple
            clearable
            collapse-tags
            collapse-tags-tooltip
            placeholder="不限"
            style="width: 100%"
          >
            <el-option
              v-for="opt in p.options || []"
              :key="opt.value"
              :label="opt.label"
              :value="opt.value"
            />
          </el-select>
        </el-form-item>
        <p v-if="strategy.params_schema.length === 0" class="dialog-hint">
          该策略无可调参数，直接运行即可。
        </p>
      </el-form>
    </template>
    <template #footer>
      <el-button @click="visibleRef = false">取消</el-button>
      <el-button type="primary" :loading="submitting" :disabled="!strategy" @click="onRun">
        开始运行
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { createRun } from '@/api/modules/screener'
import type { ScreenerParamSchema, ScreenerStrategy } from '@/api/types'

const props = defineProps<{
  visible: boolean
  strategy: ScreenerStrategy | null
}>()
const emit = defineEmits<{
  'update:visible': [v: boolean]
  created: [runId: number]
}>()

const visibleRef = ref(props.visible)
watch(() => props.visible, (v) => (visibleRef.value = v))
watch(visibleRef, (v) => emit('update:visible', v))

const params = ref<Record<string, any>>({})
const submitting = ref(false)

/** 取参数默认值：优先后端 defaults，回退 schema.default；multi 归一为数组 */
function defaultFor(p: ScreenerParamSchema): any {
  const raw = props.strategy?.defaults?.[p.name] ?? p.default
  if (p.type === 'multi') return Array.isArray(raw) ? [...raw] : []
  if (p.type === 'bool') return typeof raw === 'boolean' ? raw : null
  if (p.type === 'int' || p.type === 'float') {
    // 无真实默认值的数值参数（如硬过滤门槛）保持空，不落成 0：
    // 0 会被后端当成有效门槛，导致整批结果被过滤空。
    return typeof raw === 'number' ? raw : null
  }
  return raw == null ? '' : String(raw)
}

/** 提交前清理：数值参数为空时省略该键（后端按默认/未设置处理），显式 0 保留。 */
function buildParams(strategy: ScreenerStrategy): Record<string, any> {
  const out: Record<string, any> = {}
  for (const p of strategy.params_schema) {
    const value = params.value[p.name]
    const numeric = p.type === 'int' || p.type === 'float'
    if (numeric && (value === null || value === undefined || value === '')) {
      continue
    }
    out[p.name] = value
  }
  return out
}

/** 打开时按当前策略重建参数表单（应用 defaults） */
watch(
  () => [props.visible, props.strategy?.key] as const,
  ([visible]) => {
    if (!visible) return
    const next: Record<string, any> = {}
    for (const p of props.strategy?.params_schema || []) {
      next[p.name] = defaultFor(p)
    }
    params.value = next
    submitting.value = false
  },
  { immediate: true },
)

async function onRun() {
  const strategy = props.strategy
  if (!strategy || submitting.value) return
  submitting.value = true
  try {
    const res = await createRun({
      strategy_key: strategy.key,
      params: buildParams(strategy),
    })
    ElMessage.success('已提交选股任务')
    emit('created', res.run_id)
  } catch {
    // 失败已由拦截器提示
  } finally {
    submitting.value = false
  }
}
</script>

<style scoped>
.strategy-desc {
  margin: 0 0 var(--sp-md);
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.param-range {
  margin-left: 10px;
  font-size: 12px;
  color: var(--text-disabled);
}
.dialog-hint {
  margin: var(--sp-sm) 0 0;
  font-size: 12px;
  color: var(--text-disabled);
}
</style>
