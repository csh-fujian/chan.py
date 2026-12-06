import client from '../client'
import type {
  PortfolioAccount,
  PortfolioCashEntry,
  PortfolioImportResult,
  PortfolioSignalPnl,
  PortfolioTrade,
  PortfolioTradeInput,
  PortfolioValuation,
} from '@/api/types'

/** 账户列表（按 id 升序；无 PG 返回空数组） */
export function getAccounts() {
  return client.get<unknown, PortfolioAccount[]>('/portfolio/accounts')
}

/** 新建账户 */
export function createAccount(body: {
  name: string
  market?: string
  base_currency?: string
  initial_cash?: number
}) {
  return client.post<unknown, PortfolioAccount>('/portfolio/accounts', body)
}

/** 更新账户（仅白名单字段） */
export function updateAccount(
  id: number,
  body: Partial<Pick<PortfolioAccount, 'name' | 'market' | 'base_currency' | 'initial_cash'>>,
) {
  return client.put<unknown, PortfolioAccount>(`/portfolio/accounts/${id}`, body)
}

/** 删除账户（级联删除现金/成交/持仓） */
export function deleteAccount(id: number) {
  return client.delete<unknown, { success: boolean }>(`/portfolio/accounts/${id}`)
}

/** 成交列表（按成交日、id 升序；默认最近 500 笔） */
export function getTrades(accountId: number, limit = 500) {
  return client.get<unknown, PortfolioTrade[]>(
    `/portfolio/accounts/${accountId}/trades`,
    { params: { limit } },
  )
}

/** 新增成交（卖出超量 → 422） */
export function createTrade(accountId: number, body: PortfolioTradeInput) {
  return client.post<unknown, PortfolioTrade>(
    `/portfolio/accounts/${accountId}/trades`,
    body,
  )
}

/** 删除成交并重算持仓 */
export function deleteTrade(tradeId: number) {
  return client.delete<unknown, { success: boolean }>(`/portfolio/trades/${tradeId}`)
}

/** 持仓 + 账户汇总（实时估值） */
export function getPositions(accountId: number) {
  return client.get<unknown, PortfolioValuation>(
    `/portfolio/accounts/${accountId}/positions`,
  )
}

/** 资金流水 */
export function getCash(accountId: number) {
  return client.get<unknown, PortfolioCashEntry[]>(
    `/portfolio/accounts/${accountId}/cash`,
  )
}

/** 资金流水（正入负出） */
export function addCash(
  accountId: number,
  body: { amount: number; occurred_at: string; note?: string },
) {
  return client.post<unknown, PortfolioCashEntry>(
    `/portfolio/accounts/${accountId}/cash`,
    body,
  )
}

/** CSV 导入：dry_run 只校验；任一行失败则整批不写（大批量放宽超时） */
export function importCsv(
  accountId: number,
  body: { csv: string; dry_run?: boolean; import_id?: string },
) {
  return client.post<unknown, PortfolioImportResult>(
    `/portfolio/accounts/${accountId}/import`,
    body,
    { timeout: 180000 },
  )
}

/** 逐信号盈亏（仅统计关联 signal_event_id 的成交） */
export function getSignalPnl(
  accountId: number,
  params: { from?: string; to?: string } = {},
) {
  return client.get<unknown, PortfolioSignalPnl[]>(
    `/portfolio/accounts/${accountId}/signals`,
    { params },
  )
}
