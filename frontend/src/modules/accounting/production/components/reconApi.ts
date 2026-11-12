import { get } from "../../../../api/client";
import type { BankStatementListItem, BankStatementOut, ChannelAccountOut, PayoutListItem, PayoutOut, ReconciliationOut } from "../../../../api/types";
import { type AccOption, ACC_API } from "./accountingApi";

/** 銀行對帳與撥款對帳的 API 路徑（Task 15、16 的 HTTP 契約）。寫入一律經 `store.run`。 */
const BASE = "/api/v1/accounting";
const enc = encodeURIComponent;
export const RECON_API = {
  statements: `${BASE}/bank-statements`,
  statement: (id: string) => `${BASE}/bank-statements/${enc(id)}`,
  confirmMatches: (id: string) => `${BASE}/bank-statements/${enc(id)}/confirm-matches`,
  rematch: (id: string) => `${BASE}/bank-statements/${enc(id)}/rematch`,
  resolveLine: (id: string) => `${BASE}/bank-lines/${enc(id)}/resolve`,
  ignoreLine: (id: string) => `${BASE}/bank-lines/${enc(id)}/ignore`,
  unresolveLine: (id: string) => `${BASE}/bank-lines/${enc(id)}/unresolve`,
  reconciliation: (bankAccountId: string, period: string) => `${BASE}/bank-accounts/${enc(bankAccountId)}/reconciliation?period=${enc(period)}`,
  payouts: `${BASE}/payouts`,
  payout: (id: string) => `${BASE}/payouts/${enc(id)}`,
  payoutVerb: (id: string, verb: string) => `${BASE}/payouts/${enc(id)}/${enc(verb)}`,
  channelAccounts: "/api/v1/sales/channel-accounts",
} as const;

function qs(params: Record<string, string | null | undefined>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v) p.set(k, v);
  const s = p.toString();
  return s ? `?${s}` : "";
}

/** 後端可能回陣列或 `{items}`，兩種都接受。 */
function itemsOf<T>(res: T[] | { items?: T[] }): T[] {
  return Array.isArray(res) ? res : (res.items ?? []);
}

export async function fetchStatements(bankAccountId: string): Promise<BankStatementListItem[]> {
  return itemsOf(await get<BankStatementListItem[] | { items: BankStatementListItem[] }>(`${RECON_API.statements}${qs({ bank_account_id: bankAccountId })}`));
}

export function fetchStatement(id: string): Promise<BankStatementOut> {
  return get(RECON_API.statement(id));
}

export function fetchReconciliation(bankAccountId: string, period: string): Promise<ReconciliationOut> {
  return get(RECON_API.reconciliation(bankAccountId, period));
}

export async function fetchPayouts(channelAccountId: string, status: string): Promise<PayoutListItem[]> {
  return itemsOf(await get<PayoutListItem[] | { items: PayoutListItem[] }>(`${RECON_API.payouts}${qs({ channel_account_id: channelAccountId, status })}`));
}

export function fetchPayout(id: string): Promise<PayoutOut> {
  return get(RECON_API.payout(id));
}

/** 未封存的通路帳號（撥款對帳的篩選、銀行明細的「平台撥款」）。 */
export async function fetchChannelAccounts(): Promise<ChannelAccountOut[]> {
  const list = itemsOf(await get<ChannelAccountOut[] | { items: ChannelAccountOut[] }>(RECON_API.channelAccounts));
  return list.filter((c) => !c.archived_at);
}

/** 撥款資料的狀態（清單篩選用；後端沒給就不顯示篩選）。 */
export async function fetchPayoutStatuses(): Promise<AccOption[]> {
  const res = await get<{ payout_statuses?: AccOption[] }>(ACC_API.options);
  return res.payout_statuses ?? [];
}

/** `YYYY-MM-DD` → `YYYYMM`（調節表的月份）。 */
export function periodOf(date: string): string {
  return date.slice(0, 7).replace("-", "");
}

/**
 * 銀行明細開收款、付款、費用單：日期、金額（正數）、銀行帳戶與明細 id 用 query 帶到新單據頁，
 * 存檔時一起送出 `bank_line_id`，單據確認後後端把明細標成已對上。
 */
export const BANK_LINE_DOCS: Record<string, string> = {
  receipt: "/erp/money/receipts/new",
  payment: "/erp/money/payments/new",
  expense: "/erp/money/expenses/new",
};

export function bankLineDocPath(verb: string, line: { id: string; txn_date: string; amount: number }, bankAccountId: string): string | null {
  const base = BANK_LINE_DOCS[verb];
  if (!base) return null;
  const p = new URLSearchParams({ bank_line_id: line.id, date: line.txn_date, amount: String(Math.abs(line.amount)), bank_account_id: bankAccountId });
  return `${base}?${p.toString()}`;
}

/** 新單據頁讀 query 的銀行明細預填；沒有 `bank_line_id` 時是 null。 */
export interface BankLinePrefill {
  bank_line_id: string;
  date: string | null;
  amount: number | null;
  bank_account_id: string | null;
}

export function bankLinePrefill(query: Record<string, unknown>): BankLinePrefill | null {
  const one = (v: unknown): string | null => {
    const s = Array.isArray(v) ? v[0] : v;
    return typeof s === "string" && s.trim() ? s.trim() : null;
  };
  const id = one(query.bank_line_id);
  if (!id) return null;
  const date = one(query.date);
  const amountText = one(query.amount);
  const amount = amountText && /^\d+$/.test(amountText) ? Number(amountText) : null;
  return { bank_line_id: id, date: date && /^\d{4}-\d{2}-\d{2}$/.test(date) ? date : null, amount, bank_account_id: one(query.bank_account_id) };
}
