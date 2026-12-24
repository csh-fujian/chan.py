<template>
  <el-dialog
    v-model="visible"
    :title="isEdit ? '编辑规则' : '新建规则'"
    width="560px"
    :close-on-click-modal="false"
    append-to-body
    class="rule-dialog"
  >
    <el-form
      ref="formRef"
      :model="form"
      :rules="rules"
      label-position="top"
      @submit.prevent="onSave"
    >
      <el-form-item label="规则名" prop="name">
        <el-input v-model="form.name" placeholder="如：平安银行突破提醒" />
      </el-form-item>

      <el-form-item label="规则类型" prop="rule_type">
        <el-select
          v-model="form.rule_type"
          placeholder="选择规则类型"
          style="width: 100%"
          @change="onRuleTypeChange"
        >
          <el-option-group
            v-for="group in RULE_TYPE_GROUPS"
            :key="group.label"
            :label="group.label"
          >
            <el-option
              v-for="item in group.items"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-option-group>
        </el-select>
      </el-form-item>

      <el-form-item label="股票代码" prop="codeInput">
        <el-input
          v-model="form.codeInput"
          placeholder="单只或逗号分隔多只，如 sh.600519, sz.000001"
          clearable
        />
        <div class="field-hint">
          {{ isQuoteRule ? '行情类规则必填' : '可留空：留空表示不限股票' }}；支持逗号分隔多代码
        </div>
      </el-form-item>

      <el-form-item label="周期">
        <el-select v-model="form.kl_type" placeholder="选择周期" style="width: 100%">
          <el-option
            v-for="item in KL_OPTIONS"
            :key="item.value"
            :label="item.label"
            :value="item.value"
          />
        </el-select>
      </el-form-item>

      <!-- 动态参数 -->
      <div class="param-group">
        <div class="param-title">规则参数</div>

        <!-- 阈值类：价格 / 涨跌幅 / 量比 / RSI / 浮亏 -->
        <el-form-item v-if="hasThreshold" :label="thresholdLabel">
          <el-input-number
            v-model="form.threshold"
            :precision="2"
            :step="thresholdStep"
            :min="thresholdMin"
            :max="thresholdMax"
            style="width: 100%"
          />
        </el-form-item>

        <!-- RSI 周期与上下 -->
        <template v-if="form.rule_type === 'rsi_threshold'">
          <el-form-item label="RSI 周期">
            <el-input-number
              v-model="form.period"
              :min="2"
              :max="120"
              :step="1"
              style="width: 100%"
            />
          </el-form-item>
          <el-form-item label="判定方向">
            <el-radio-group v-model="form.above">
              <el-radio :value="true">高于阈值</el-radio>
              <el-radio :value="false">低于阈值</el-radio>
            </el-radio-group>
          </el-form-item>
        </template>

        <!-- 均线快慢 -->
        <template v-if="form.rule_type === 'ma_cross'">
          <el-form-item label="快线周期">
            <el-input-number v-model="form.fast" :min="2" :max="250" :step="1" style="width: 100%" />
          </el-form-item>
          <el-form-item label="慢线周期">
            <el-input-number v-model="form.slow" :min="3" :max="500" :step="1" style="width: 100%" />
          </el-form-item>
        </template>

        <!-- 买卖点类型多选 -->
        <el-form-item v-if="form.rule_type === 'bsp_new'" label="买卖点类型（可多选，留空=全部）">
          <el-select
            v-model="form.types"
            multiple
            collapse-tags
            collapse-tags-tooltip
            placeholder="全部类型"
            style="width: 100%"
          >
            <el-option
              v-for="item in BSP_TYPE_OPTIONS"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
        </el-form-item>

        <!-- 形态 / 策略类型（自由填写） -->
        <el-form-item
          v-if="form.rule_type === 'pattern_new' || form.rule_type === 'strategy_new'"
          label="类型过滤（逗号分隔，留空=全部）"
        >
          <el-input
            v-model="form.typesText"
            :placeholder="form.rule_type === 'pattern_new' ? '如 w_bottom, box_breakout' : '如 success, failed'"
            clearable
          />
        </el-form-item>

        <!-- 信号类最低评分 -->
        <el-form-item v-if="isSignalRule" label="最低评分（留空=不限）">
          <el-input-number
            v-model="form.min_score"
            :min="0"
            :max="100"
            :step="5"
            :precision="0"
            style="width: 100%"
          />
        </el-form-item>

        <div v-if="!hasParamFields" class="param-empty">
          该规则无需额外参数（MACD 固定 12/26/9）。
        </div>
      </div>

      <!-- 抑制设置 -->
      <div class="param-group">
        <div class="param-title">触发抑制</div>
        <el-form-item label="冷却分钟（0 = 不限）">
          <el-input-number
            v-model="form.cooldown_minutes"
            :min="0"
            :max="10080"
            :step="30"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="单日触发上限（0 = 不限）">
          <el-input-number
            v-model="form.max_triggers_per_day"
            :min="0"
            :max="1000"
            :step="1"
            style="width: 100%"
          />
        </el-form-item>
      </div>

      <el-form-item label="启用状态">
        <el-switch v-model="form.enabled" />
      </el-form-item>
    </el-form>

    <template #footer>
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="saving" @click="onSave">保存规则</el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { ref, reactive, watch, computed } from 'vue'
import { ElMessage, type FormInstance, type FormRules } from 'element-plus'
import * as alertsApi from '@/api/modules/alerts'
import type { AlertRule, AlertRuleParams } from '@/api/types'

const props = defineProps<{
  modelValue: boolean
  rule: AlertRule | null
}>()
const emit = defineEmits<{
  'update:modelValue': [v: boolean]
  saved: []
}>()

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit('update:modelValue', v),
})

const isEdit = computed(() => !!props.rule)

const RULE_TYPE_GROUPS = [
  {
    label: '行情类',
    items: [
      { value: 'price_above', label: '价格高于阈值' },
      { value: 'price_below', label: '价格低于阈值' },
      { value: 'price_cross_below', label: '价格下破阈值（穿越）' },
      { value: 'price_cross_above', label: '价格上破阈值（穿越）' },
      { value: 'pct_change', label: '涨跌幅阈值' },
      { value: 'volume_ratio', label: '量比阈值' },
      { value: 'ma_cross', label: '均线金叉' },
      { value: 'macd_cross', label: 'MACD 金叉' },
      { value: 'rsi_threshold', label: 'RSI 阈值' },
    ],
  },
  {
    label: '信号类',
    items: [
      { value: 'bsp_new', label: '新买卖点' },
      { value: 'pattern_new', label: '新形态信号' },
      { value: 'strategy_new', label: '新策略信号' },
    ],
  },
  {
    label: '监控类',
    items: [{ value: 'monitor_pnl', label: '监控浮亏' }],
  },
]

const QUOTE_RULE_TYPES = new Set([
  'price_above',
  'price_below',
  'price_cross_below',
  'price_cross_above',
  'pct_change',
  'volume_ratio',
  'ma_cross',
  'macd_cross',
  'rsi_threshold',
])

const SIGNAL_RULE_TYPES = new Set(['bsp_new', 'pattern_new', 'strategy_new'])

const KL_OPTIONS = [
  { value: 'D', label: '日线' },
  { value: '60m', label: '60分钟' },
  { value: '30m', label: '30分钟' },
  { value: '5m', label: '5分钟' },
  { value: 'W', label: '周线' },
  { value: 'M', label: '月线' },
]

const BSP_TYPE_OPTIONS = [
  { value: '1', label: '1B' },
  { value: '1p', label: 'PZ-B' },
  { value: '2', label: '2B' },
  { value: '2s', label: 'L2B' },
  { value: '3a', label: '3B（后）' },
  { value: '3b', label: '3B（内）' },
]

const isQuoteRule = computed(() => QUOTE_RULE_TYPES.has(form.rule_type))
const isSignalRule = computed(() => SIGNAL_RULE_TYPES.has(form.rule_type))
const hasThreshold = computed(() =>
  [
    'price_above',
    'price_below',
    'price_cross_below',
    'price_cross_above',
    'pct_change',
    'volume_ratio',
    'rsi_threshold',
    'monitor_pnl',
  ].includes(form.rule_type),
)
const hasParamFields = computed(
  () => hasThreshold.value || ['ma_cross', 'rsi_threshold', 'bsp_new', 'pattern_new', 'strategy_new'].includes(form.rule_type),
)

const thresholdLabel = computed(() => {
  switch (form.rule_type) {
    case 'price_above':
    case 'price_below':
    case 'price_cross_below':
    case 'price_cross_above':
      return '价格阈值'
    case 'pct_change':
      return '涨跌幅阈值（%，负数为跌幅）'
    case 'volume_ratio':
      return '量比阈值'
    case 'rsi_threshold':
      return 'RSI 阈值'
    case 'monitor_pnl':
      return '浮亏阈值（%，取绝对值）'
    default:
      return '阈值'
  }
})

const thresholdStep = computed(() => {
  if (form.rule_type === 'volume_ratio') return 0.1
  if (form.rule_type === 'rsi_threshold') return 1
  if (form.rule_type === 'pct_change' || form.rule_type === 'monitor_pnl') return 0.5
  return 0.01
})

const thresholdMin = computed(() => {
  if (form.rule_type === 'rsi_threshold') return 0
  if (form.rule_type === 'pct_change') return -100
  return 0
})

const thresholdMax = computed(() => {
  if (form.rule_type === 'rsi_threshold') return 100
  return undefined
})

interface RuleForm {
  name: string
  rule_type: string
  codeInput: string
  kl_type: string
  threshold: number | undefined
  fast: number
  slow: number
  period: number
  above: boolean
  types: string[]
  typesText: string
  min_score: number | undefined
  cooldown_minutes: number
  max_triggers_per_day: number
  enabled: boolean
}

const form = reactive<RuleForm>({
  name: '',
  rule_type: 'price_above',
  codeInput: '',
  kl_type: 'D',
  threshold: undefined,
  fast: 5,
  slow: 20,
  period: 14,
  above: true,
  types: [],
  typesText: '',
  min_score: undefined,
  cooldown_minutes: 240,
  max_triggers_per_day: 3,
  enabled: true,
})

const formRef = ref<FormInstance>()
const saving = ref(false)

const rules: FormRules = {
  name: [{ required: true, message: '请输入规则名', trigger: 'blur' }],
  rule_type: [{ required: true, message: '请选择规则类型', trigger: 'change' }],
  codeInput: [
    {
      validator: (_rule, value: string, callback) => {
        if (isQuoteRule.value && !String(value || '').trim()) {
          callback(new Error('行情类规则需要股票代码'))
          return
        }
        callback()
      },
      trigger: 'blur',
    },
  ],
}

function applyTypeDefaults(ruleType: string) {
  form.threshold = undefined
  form.fast = 5
  form.slow = 20
  form.period = 14
  form.above = true
  form.types = []
  form.typesText = ''
  form.min_score = undefined

  switch (ruleType) {
    case 'pct_change':
      form.threshold = 3
      break
    case 'volume_ratio':
      form.threshold = 1.5
      break
    case 'rsi_threshold':
      form.threshold = 70
      break
    case 'monitor_pnl':
      form.threshold = 5
      break
  }
}

function onRuleTypeChange(value: string) {
  applyTypeDefaults(value)
  formRef.value?.clearValidate('codeInput')
}

function resetForm() {
  Object.assign(form, {
    name: '',
    rule_type: 'price_above',
    codeInput: '',
    kl_type: 'D',
    cooldown_minutes: 240,
    max_triggers_per_day: 3,
    enabled: true,
  })
  applyTypeDefaults('price_above')
}

function fillFromRule(rule: AlertRule) {
  const params = (rule.params || {}) as AlertRuleParams
  const types = Array.isArray(params.types) ? params.types.map(String) : []
  Object.assign(form, {
    name: rule.name,
    rule_type: rule.rule_type || 'price_above',
    codeInput: rule.codes?.length ? rule.codes.join(', ') : rule.code || '',
    kl_type: rule.kl_type || 'D',
    threshold: Number.isFinite(Number(params.threshold)) ? Number(params.threshold) : undefined,
    fast: Number(params.fast) || 5,
    slow: Number(params.slow) || 20,
    period: Number(params.period) || 14,
    above: params.above !== false,
    types: rule.rule_type === 'bsp_new' ? types : [],
    typesText:
      rule.rule_type === 'bsp_new' ? '' : types.join(', '),
    min_score: Number.isFinite(Number(params.min_score)) ? Number(params.min_score) : undefined,
    cooldown_minutes: rule.cooldown_minutes ?? 240,
    max_triggers_per_day: rule.max_triggers_per_day ?? 3,
    enabled: rule.enabled,
  })
}

watch(
  () => props.modelValue,
  (open) => {
    if (!open) return
    if (props.rule) fillFromRule(props.rule)
    else resetForm()
    formRef.value?.clearValidate()
  },
)

function parseCodes(input: string): string[] {
  const out: string[] = []
  for (const part of String(input || '').split(/[,，\s]+/)) {
    const code = part.trim()
    if (code && !out.includes(code)) out.push(code)
  }
  return out
}

function splitTypes(input: string): string[] {
  const out: string[] = []
  for (const part of String(input || '').split(/[,，\s]+/)) {
    const item = part.trim()
    if (item && !out.includes(item)) out.push(item)
  }
  return out
}

function buildParams(): AlertRuleParams {
  const type = form.rule_type
  if (type === 'ma_cross') {
    return { fast: form.fast, slow: form.slow }
  }
  if (type === 'macd_cross') {
    return {}
  }
  if (type === 'rsi_threshold') {
    return { period: form.period, threshold: form.threshold, above: form.above }
  }
  if (type === 'bsp_new') {
    const params: AlertRuleParams = { types: [...form.types] }
    if (form.min_score != null) params.min_score = form.min_score
    return params
  }
  if (type === 'pattern_new' || type === 'strategy_new') {
    const params: AlertRuleParams = { types: splitTypes(form.typesText) }
    if (form.min_score != null) params.min_score = form.min_score
    return params
  }
  return { threshold: form.threshold }
}

function validateParams(): boolean {
  if (hasThreshold.value && form.threshold == null) {
    ElMessage.warning('请填写规则阈值')
    return false
  }
  if (
    (form.rule_type === 'price_cross_below' || form.rule_type === 'price_cross_above') &&
    !(Number(form.threshold) > 0)
  ) {
    ElMessage.warning('价格阈值必须为正数')
    return false
  }
  if (form.rule_type === 'ma_cross' && (!Number.isFinite(form.fast) || !Number.isFinite(form.slow))) {
    ElMessage.warning('请填写快线与慢线周期')
    return false
  }
  if (form.rule_type === 'ma_cross' && form.fast >= form.slow) {
    ElMessage.warning('快线周期必须小于慢线周期')
    return false
  }
  if (form.rule_type === 'rsi_threshold' && form.period < 2) {
    ElMessage.warning('RSI 周期至少为 2')
    return false
  }
  return true
}

async function onSave() {
  if (!formRef.value) return
  await formRef.value.validate(async (valid) => {
    if (!valid || !validateParams()) return
    const codes = parseCodes(form.codeInput)
    const payload = {
      name: form.name.trim(),
      rule_type: form.rule_type,
      code: codes[0] || '',
      codes,
      kl_type: form.kl_type,
      params: buildParams(),
      cooldown_minutes: form.cooldown_minutes,
      max_triggers_per_day: form.max_triggers_per_day,
      enabled: form.enabled,
    }
    saving.value = true
    try {
      if (props.rule) {
        await alertsApi.updateRule(props.rule.id, payload)
        ElMessage.success('规则已更新')
      } else {
        await alertsApi.createRule(payload)
        ElMessage.success('规则已创建')
      }
      visible.value = false
      emit('saved')
    } catch {
      // 错误已由拦截器处理
    } finally {
      saving.value = false
    }
  })
}
</script>

<style scoped>
.rule-dialog :deep(.el-dialog__body) {
  padding-top: 8px;
  max-height: 68vh;
  overflow-y: auto;
}
.field-hint {
  font-size: 11px;
  color: var(--text-disabled);
  line-height: 1.4;
  margin-top: 2px;
}
.param-group {
  border: 1px solid var(--border-base);
  border-radius: var(--r-md);
  padding: var(--sp-md) var(--sp-md) 2px;
  margin-bottom: var(--sp-md);
}
.param-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: var(--sp-sm);
}
.param-empty {
  font-size: 12px;
  color: var(--text-disabled);
  padding-bottom: var(--sp-md);
}
</style>
