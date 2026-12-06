<template>
  <div class="page-layout">
    <div class="main-panel">
      <div class="portfolio-page">
        <!-- 账户与操作 -->
        <div class="toolbar reveal reveal--1">
          <span class="toolbar__label">账户</span>
          <el-select
            v-model="accountId"
            placeholder="选择账户"
            style="width: 200px"
            :disabled="loadingAccounts || !accounts.length"
          >
            <el-option
              v-for="acc in accounts"
              :key="acc.id"
              :label="acc.name"
              :value="acc.id"
            />
          </el-select>
          <button
            v-permission="'portfolio:manage'"
            class="btn btn--default btn--sm"
            @click="openAccountDialog"
          >
            新建账户
          </button>
          <span class="spacer"></span>
          <button class="btn btn--default btn--sm" :disabled="!accountId" @click="refreshAll">
            刷新
          </button>
          <button
            v-permission="'portfolio:manage'"
            class="btn btn--default btn--sm"
            :disabled="!accountId"
            @click="importVisible = true"
          >
            导入 CSV
          </button>
          <button
            v-permission="'portfolio:manage'"
            class="btn btn--primary btn--sm"
            :disabled="!accountId"
            @click="tradeVisible = true"
          >
            新增成交
          </button>
          <button
            v-permission="'portfolio:manage'"
            class="btn btn--default btn--sm"
            :disabled="!accountId"
            @click="openCashDialog"
          >
            现金存取
          </button>
        </div>

        <div v-if="!loadingAccounts && !accounts.length" class="panel empty-account reveal reveal--2">
          <EmptyState description="尚无组合账户，先新建一个账户" />
        </div>

        <template v-else>
          <!-- 汇总卡片 -->
          <div class="stat-row reveal reveal--2">
            <StatCard label="总资产" :value="fmtMoney(summary.total_assets)" foot="现金 + 持仓市值" />
            <StatCard label="市值" :value="fmtMoney(summary.market_value)" foot="有行情的持仓" />
            <StatCard label="现金" :value="fmtMoney(summary.cash)" foot="初始资金 + 资金流水" />
            <StatCard
              label="总盈亏"
              :value="fmtMoney(summary.total_pnl)"
              :trend="summary.total_pnl >= 0 ? 'up' : 'down'"
              foot="已实现 + 浮动"
            />
            <StatCard
              label="已实现"
              :value="fmtMoney(summary.realized_pnl_total)"
              :trend="summary.realized_pnl_total >= 0 ? 'up' : 'down'"
              foot="生命周期已实现盈亏"
            />
          </div>

          <!-- 持仓 -->
          <Panel
            title="持仓"
            :sub="`${positions.length} 只 · 浮动盈亏 ${fmtMoney(summary.unrealized_pnl)}`"
            flush
            class="reveal reveal--3"
          >
            <el-table
              v-loading="loadingPositions"
              :data="positions"
              row-key="code"
              style="width: 100%"
              empty-text="当前无持仓"
            >
              <el-table-column label="代码" width="120">
                <template #default="{ row }">
                  <span class="mono">{{ row.code }}</span>
                </template>
              </el-table-column>
              <el-table-column label="名称" min-width="110">
                <template #default="{ row }">
                  <span>{{ row.name || '--' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="数量" width="110" align="right">
                <template #default="{ row }">
                  <span class="num">{{ fmtQty(row.qty) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="成本" width="110" align="right">
                <template #default="{ row }">
                  <span class="num">{{ fmtPrice(row.avg_cost, 4) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="现价" width="110" align="right">
                <template #default="{ row }">
                  <span class="num">{{ fmtPrice(row.price) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="市值" width="130" align="right">
                <template #default="{ row }">
                  <span class="num">{{ fmtMoney(row.market_value) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="浮盈" width="150" align="right">
                <template #default="{ row }">
                  <span v-if="row.unrealized_pnl != null" class="num" :class="pnlClass(row.unrealized_pnl)">
                    {{ fmtMoney(row.unrealized_pnl) }}
                    <span v-if="row.pnl_pct != null">（{{ fmtPct(row.pnl_pct) }}）</span>
                  </span>
                  <span v-else class="text-disabled">--</span>
                </template>
              </el-table-column>
              <el-table-column label="持仓权重（占持仓市值）" width="180" align="right">
                <template #default="{ row }">
                  <span class="num">{{ row.weight != null ? `${row.weight.toFixed(2)}%` : '--' }}</span>
                </template>
              </el-table-column>
            </el-table>
          </Panel>

          <!-- 成交 -->
          <Panel
            title="成交记录"
            :sub="`最近 ${trades.length} 笔`"
            flush
            class="reveal reveal--4"
          >
            <el-table
              v-loading="loadingTrades"
              :data="trades"
              row-key="id"
              style="width: 100%"
              empty-text="暂无成交记录，可新增或导入 CSV"
            >
              <el-table-column label="成交日" width="110">
                <template #default="{ row }">
                  <span class="num">{{ row.traded_at }}</span>
                </template>
              </el-table-column>
              <el-table-column label="代码" width="120">
                <template #default="{ row }">
                  <span class="mono">{{ row.code }}</span>
                </template>
              </el-table-column>
              <el-table-column label="方向" width="80" align="center">
                <template #default="{ row }">
                  <span class="badge" :class="row.side === 'buy' ? 'badge--rise' : 'badge--fall'">
                    {{ row.side === 'buy' ? '买入' : '卖出' }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="数量" width="110" align="right">
                <template #default="{ row }">
                  <span class="num">{{ fmtQty(row.qty) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="价格" width="110" align="right">
                <template #default="{ row }">
                  <span class="num">{{ fmtPrice(row.price) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="费用" width="100" align="right">
                <template #default="{ row }">
                  <span class="num">{{ fmtPrice(row.fee) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="备注" min-width="160">
                <template #default="{ row }">
                  <span class="note-text" :title="row.note">{{ row.note || '--' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="80" align="right">
                <template #default="{ row }">
                  <button
                    v-permission="'portfolio:manage'"
                    class="link-action link-action--danger"
                    @click="onDeleteTrade(row)"
                  >
                    删除
                  </button>
                </template>
              </el-table-column>
            </el-table>
          </Panel>
        </template>
      </div>
    </div>

    <!-- 新建账户 -->
    <el-dialog v-model="accountVisible" title="新建账户" width="440px" append-to-body>
      <el-form label-width="90px" @submit.prevent>
        <el-form-item label="账户名称" required>
          <el-input v-model="accountForm.name" placeholder="如 实盘 / 模拟" clearable />
        </el-form-item>
        <el-form-item label="初始资金">
          <el-input-number
            v-model="accountForm.initial_cash"
            :min="0"
            :precision="2"
            :step="10000"
            controls-position="right"
            style="width: 100%"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="accountVisible = false">取消</el-button>
        <el-button type="primary" :loading="creatingAccount" @click="onCreateAccount">
          创建
        </el-button>
      </template>
    </el-dialog>

    <!-- 现金存取 -->
    <el-dialog v-model="cashVisible" title="现金存取" width="520px" append-to-body>
      <el-form label-width="88px" @submit.prevent>
        <el-form-item label="金额" required>
          <el-input-number
            v-model="cashForm.amount"
            :precision="2"
            :step="1000"
            controls-position="right"
            style="width: 100%"
          />
          <p class="form-hint">正数入金、负数出金；现金随成交自动记账，手工现金仅存取</p>
        </el-form-item>
        <el-form-item label="发生日" required>
          <el-date-picker
            v-model="cashForm.occurred_at"
            type="date"
            value-format="YYYY-MM-DD"
            placeholder="选择日期"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="cashForm.note" placeholder="可选" clearable />
        </el-form-item>
      </el-form>

      <div class="cash-list">
        <div class="cash-list__head">资金流水（最近 {{ cashEntries.length }} 笔）</div>
        <div v-if="!cashEntries.length" class="cash-list__empty">暂无流水</div>
        <div v-for="entry in cashEntries" :key="entry.id" class="cash-item">
          <span class="num">{{ entry.occurred_at }}</span>
          <span class="num" :class="entry.amount >= 0 ? 'text-rise' : 'text-fall'">
            {{ entry.amount >= 0 ? '+' : '' }}{{ fmtPrice(entry.amount, 2) }}
          </span>
          <span class="cash-item__note">{{ entry.note || '--' }}</span>
        </div>
      </div>

      <template #footer>
        <el-button @click="cashVisible = false">取消</el-button>
        <el-button type="primary" :loading="savingCash" @click="onAddCash">保存</el-button>
      </template>
    </el-dialog>

    <TradeDialog
      v-model:visible="tradeVisible"
      :account-id="accountId"
      @done="onDialogDone"
    />
    <ImportDialog
      v-model:visible="importVisible"
      :account-id="accountId"
      @done="onDialogDone"
    />
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import Panel from '@/components/ui/Panel.vue'
import StatCard from '@/components/ui/StatCard.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import TradeDialog from './TradeDialog.vue'
import ImportDialog from './ImportDialog.vue'
import {
  addCash,
  createAccount,
  deleteTrade,
  getAccounts,
  getCash,
  getPositions,
  getTrades,
} from '@/api/modules/portfolio'
import type {
  PortfolioAccount,
  PortfolioCashEntry,
  PortfolioPosition,
  PortfolioSummary,
  PortfolioTrade,
} from '@/api/types'

defineOptions({ name: 'PortfolioView' })

// ---- 账户 ----
const accounts = ref<PortfolioAccount[]>([])
const accountId = ref<number | null>(null)
const loadingAccounts = ref(false)

const accountVisible = ref(false)
const creatingAccount = ref(false)
const accountForm = ref({ name: '', initial_cash: 100000 })

// ---- 数据 ----
const positions = ref<PortfolioPosition[]>([])
const trades = ref<PortfolioTrade[]>([])
const cashEntries = ref<PortfolioCashEntry[]>([])
const summary = ref<PortfolioSummary>({
  cash: 0,
  market_value: 0,
  total_assets: 0,
  total_pnl: 0,
  realized_pnl_total: 0,
  unrealized_pnl: 0,
  position_count: 0,
})
const loadingPositions = ref(false)
const loadingTrades = ref(false)

// ---- 对话框 ----
const tradeVisible = ref(false)
const importVisible = ref(false)
const cashVisible = ref(false)
const savingCash = ref(false)
const cashForm = ref({ amount: 0, occurred_at: today(), note: '' })

function today(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

// ---- 加载 ----
async function loadAccounts() {
  loadingAccounts.value = true
  try {
    accounts.value = await getAccounts()
    const exists = accounts.value.some((acc) => acc.id === accountId.value)
    if (!exists) {
      accountId.value = accounts.value.length ? accounts.value[0].id : null
    }
  } catch {
    accounts.value = []
    accountId.value = null
  } finally {
    loadingAccounts.value = false
  }
}

async function loadAccountData() {
  const id = accountId.value
  if (id == null) {
    positions.value = []
    trades.value = []
    cashEntries.value = []
    return
  }
  loadingPositions.value = true
  loadingTrades.value = true
  try {
    const [valuation, tradeRows, cashRows] = await Promise.all([
      getPositions(id),
      getTrades(id, 500),
      getCash(id),
    ])
    if (id !== accountId.value) return
    positions.value = valuation?.positions ?? []
    summary.value = valuation?.summary ?? summary.value
    trades.value = tradeRows ?? []
    cashEntries.value = [...(cashRows ?? [])].reverse()
  } catch {
    // 失败已由拦截器提示；保留上次数据
  } finally {
    loadingPositions.value = false
    loadingTrades.value = false
  }
}

function refreshAll() {
  void loadAccounts()
  void loadAccountData()
}

function onDialogDone() {
  void loadAccountData()
}

watch(accountId, () => {
  void loadAccountData()
})

onMounted(() => {
  void loadAccounts()
})

// ---- 新建账户 ----
function openAccountDialog() {
  accountForm.value = { name: '', initial_cash: 100000 }
  accountVisible.value = true
}

async function onCreateAccount() {
  const name = accountForm.value.name.trim()
  if (!name) {
    ElMessage.warning('请填写账户名称')
    return
  }
  creatingAccount.value = true
  try {
    const created = await createAccount({
      name,
      initial_cash: accountForm.value.initial_cash ?? 0,
    })
    accountVisible.value = false
    await loadAccounts()
    accountId.value = created.id
    ElMessage.success('账户已创建')
  } catch {
    // 失败已由拦截器提示（409 重名等）
  } finally {
    creatingAccount.value = false
  }
}

// ---- 现金 ----
function openCashDialog() {
  cashForm.value = { amount: 0, occurred_at: today(), note: '' }
  cashVisible.value = true
}

async function onAddCash() {
  if (!accountId.value) return
  if (!cashForm.value.amount) {
    ElMessage.warning('请填写金额（正数入金、负数出金）')
    return
  }
  if (!cashForm.value.occurred_at) {
    ElMessage.warning('请选择发生日')
    return
  }
  savingCash.value = true
  try {
    await addCash(accountId.value, {
      amount: cashForm.value.amount,
      occurred_at: cashForm.value.occurred_at,
      note: cashForm.value.note,
    })
    ElMessage.success('资金流水已保存')
    cashVisible.value = false
    void loadAccountData()
  } catch {
    // 失败已由拦截器提示
  } finally {
    savingCash.value = false
  }
}

// ---- 删除成交 ----
async function onDeleteTrade(trade: PortfolioTrade) {
  try {
    await ElMessageBox.confirm(
      `确认删除 ${trade.traded_at} ${trade.code} ${trade.side === 'buy' ? '买入' : '卖出'} ${fmtQty(
        trade.qty,
      )} 股？删除后会重算持仓。`,
      '删除成交',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await deleteTrade(trade.id)
    ElMessage.success('成交已删除')
    void loadAccountData()
  } catch {
    // 失败已由拦截器提示
  }
}

// ---- 展示工具 ----
function fmtMoney(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '--'
  return `¥${value.toLocaleString('zh-CN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`
}

function fmtPrice(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return '--'
  return value.toLocaleString('zh-CN', {
    minimumFractionDigits: Math.min(digits, 2),
    maximumFractionDigits: digits,
  })
}

function fmtQty(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '--'
  return value.toLocaleString('zh-CN', {
    minimumFractionDigits: 0,
    maximumFractionDigits: 2,
  })
}

function fmtPct(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '--'
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`
}

function pnlClass(value: number): string {
  if (value > 0) return 'text-rise'
  if (value < 0) return 'text-fall'
  return ''
}
</script>

<style scoped>
.portfolio-page {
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
.stat-row {
  display: flex;
  gap: var(--sp-lg);
  flex-wrap: wrap;
}
.stat-row > * {
  flex: 1;
  min-width: 150px;
}
.empty-account {
  padding: var(--sp-xl);
}
.note-text {
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-secondary);
  font-size: 12px;
}
.link-action {
  border: none;
  background: none;
  padding: 0;
  cursor: pointer;
  font-size: 12px;
  color: var(--accent-hover);
}
.link-action--danger {
  color: var(--rise);
}
.link-action:hover {
  text-decoration: underline;
}
.form-hint {
  margin: 4px 0 0;
  width: 100%;
  font-size: 12px;
  color: var(--text-disabled);
}
.cash-list {
  margin-top: var(--sp-sm);
  border-top: 1px solid var(--border-base);
  padding-top: var(--sp-sm);
  max-height: 180px;
  overflow-y: auto;
}
.cash-list__head {
  font-size: 12px;
  color: var(--text-disabled);
  margin-bottom: 6px;
}
.cash-list__empty {
  font-size: 12px;
  color: var(--text-disabled);
  padding: 8px 0;
}
.cash-item {
  display: flex;
  align-items: center;
  gap: var(--sp-md);
  font-size: 12px;
  padding: 3px 0;
}
.cash-item__note {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-secondary);
}
</style>
