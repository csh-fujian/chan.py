<template>
  <el-dialog v-model="visibleRef" title="新增成交" width="520px" append-to-body>
    <el-form label-width="88px" @submit.prevent>
      <el-form-item label="成交日" required>
        <el-date-picker
          v-model="form.traded_at"
          type="date"
          value-format="YYYY-MM-DD"
          placeholder="选择成交日"
          style="width: 100%"
        />
      </el-form-item>
      <el-form-item label="代码" required>
        <el-input v-model="form.code" placeholder="如 600000 / sz.000001" clearable />
      </el-form-item>
      <el-form-item label="方向" required>
        <el-radio-group v-model="form.side">
          <el-radio-button value="buy">买入</el-radio-button>
          <el-radio-button value="sell">卖出</el-radio-button>
        </el-radio-group>
      </el-form-item>
      <el-form-item label="数量" required>
        <el-input-number
          v-model="form.qty"
          :min="0.0001"
          :precision="2"
          :step="100"
          controls-position="right"
          style="width: 100%"
        />
      </el-form-item>
      <el-form-item label="价格" required>
        <el-input-number
          v-model="form.price"
          :min="0.0001"
          :precision="4"
          :step="0.01"
          controls-position="right"
          style="width: 100%"
        />
      </el-form-item>
      <el-form-item label="费用">
        <el-input-number
          v-model="form.fee"
          :min="0"
          :precision="2"
          :step="1"
          controls-position="right"
          style="width: 100%"
        />
      </el-form-item>
      <el-form-item label="信号ID">
        <el-input-number
          v-model="form.signal_event_id"
          :min="1"
          :step="1"
          :precision="0"
          controls-position="right"
          placeholder="可选，用于逐信号盈亏"
          style="width: 100%"
        />
      </el-form-item>
      <el-form-item label="备注">
        <el-input v-model="form.note" placeholder="可选" clearable />
      </el-form-item>
    </el-form>
    <template #footer>
      <el-button @click="visibleRef = false">取消</el-button>
      <el-button type="primary" :loading="submitting" @click="onSubmit">保存</el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { createTrade } from '@/api/modules/portfolio'
import type { PortfolioSide } from '@/api/types'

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

function today(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

function blankForm() {
  return {
    traded_at: today(),
    code: '',
    side: 'buy' as PortfolioSide,
    qty: 100,
    price: 10,
    fee: 0,
    note: '',
    signal_event_id: undefined as number | undefined,
  }
}

const form = ref(blankForm())
const submitting = ref(false)

watch(
  () => props.visible,
  (visible) => {
    if (visible) {
      form.value = blankForm()
      submitting.value = false
    }
  },
)

async function onSubmit() {
  if (!props.accountId) {
    ElMessage.warning('请先选择账户')
    return
  }
  if (!form.value.code.trim()) {
    ElMessage.warning('请填写股票代码')
    return
  }
  if (!form.value.traded_at) {
    ElMessage.warning('请选择成交日')
    return
  }
  if (!form.value.qty || form.value.qty <= 0) {
    ElMessage.warning('数量必须大于 0')
    return
  }
  if (!form.value.price || form.value.price <= 0) {
    ElMessage.warning('价格必须大于 0')
    return
  }
  submitting.value = true
  try {
    await createTrade(props.accountId, {
      code: form.value.code.trim(),
      side: form.value.side,
      qty: form.value.qty,
      price: form.value.price,
      fee: form.value.fee ?? 0,
      traded_at: form.value.traded_at,
      note: form.value.note,
      signal_event_id: form.value.signal_event_id ?? null,
    })
    ElMessage.success('成交已保存')
    visibleRef.value = false
    emit('done')
  } catch {
    // 失败已由拦截器提示（422 / 503）
  } finally {
    submitting.value = false
  }
}
</script>
