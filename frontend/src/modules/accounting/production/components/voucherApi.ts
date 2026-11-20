import { get } from "../../../../api/client";
import type { AccAction, AccountOut, OpeningItemOut, OpeningStatusOut, PostingPendingItem, VoucherLineOut, VoucherListItem, VoucherOut } from "../../../../api/types";

/** 傳票、入帳待處理與期初餘額的 API 路徑（Task 4、5、6 的 HTTP 契約）。寫入一律經 `store.run`。 */
const BASE = "/api/v1/accounting";
export const VOUCHER_API = {
  vouchers: `${BASE}/vouchers`,
  voucher: (id: string) => `${BASE}/vouchers/${encodeURIComponent(id)}`,
  action: (id: string, verb: string) => `${BASE}/vouchers/${encodeURIComponent(id)}/${encodeURIComponent(verb)}`,
  pending: `${BASE}/posting/pending`,
  retry: `${BASE}/posting/retry`,
  completeManually: `${BASE}/posting/complete-manually`,
  backfillRetry: `${BASE}/posting/backfill-retry`,
  opening: `${BASE}/opening`,
  openingPost: `${BASE}/opening/post`,
  openingSkip: `${BASE}/opening/skip`,
  openingReverse: `${BASE}/opening/reverse`,
  openingItems: `${BASE}/opening/open-items`,
  openingItem: (id: string) => `${BASE}/opening/open-items/${encodeURIComponent(id)}`,
  postingPeriods: `${BASE}/voucher-periods`,
} as const;

export interface VoucherQuery {
  period?: string;
  status?: string;
  q?: string;
  source_doc_kind?: string;
  source_doc_id?: string;
  cursor?: string | null;
  limit?: number;
}

export function fetchVouchers(
  query: VoucherQuery,
): Promise<{ items: VoucherListItem[]; next_cursor: string | null; create_actions?: AccAction[]; periods?: { value: string; label: string }[] }> {
  const p = new URLSearchParams();
  for (const key of ["period", "status", "q", "source_doc_kind", "source_doc_id", "cursor"] as const) {
    const v = query[key];
    if (typeof v === "string" && v.trim()) p.set(key, v.trim());
  }
  if (query.limit) p.set("limit", String(query.limit));
  const qs = p.toString();
  return get(qs ? `${VOUCHER_API.vouchers}?${qs}` : VOUCHER_API.vouchers);
}

export function fetchVoucher(id: string): Promise<VoucherOut> {
  return get(VOUCHER_API.voucher(id));
}

/** 入帳待處理清單之外的問題（例如補上傳票的背景工作沒有完成），文字與動作都由後端給。 */
export interface PostingPendingNotice {
  code: string;
  message: string;
  actions: AccAction[];
}

export function fetchPending(): Promise<{ items: PostingPendingItem[]; notices?: PostingPendingNotice[] }> {
  return get(VOUCHER_API.pending);
}

export function fetchOpening(): Promise<OpeningStatusOut> {
  return get(VOUCHER_API.opening);
}

export function fetchOpeningItems(): Promise<{ items: OpeningItemOut[]; create_actions?: AccAction[] }> {
  return get(VOUCHER_API.openingItems);
}

/**
 * 新增或修改傳票時可以選的期別（第一個 `""` 是跟傳票日期同一個月，之後是決算調整期），後端給。
 * 決算調整期帶 `voucher_date`：傳票日期固定是那個會計年度的最後一天。
 */
export interface PostingPeriodOption {
  value: string;
  label: string;
  voucher_date?: string | null;
}

export async function fetchPostingPeriods(): Promise<PostingPeriodOption[]> {
  const res = await get<{ items?: PostingPeriodOption[] }>(VOUCHER_API.postingPeriods);
  return res.items ?? [];
}

const GROUP = /\B(?=(\d{3})+(?!\d))/g;

/** 整數元加千分位，例如 10500 → "10,500"。 */
export function yuan(n: number): string {
  const s = Math.abs(Math.trunc(n)).toString().replace(GROUP, ",");
  return n < 0 ? `-${s}` : s;
}

/**
 * 使用者輸入的金額 → 整數元：全形轉半形（NFKC）、去掉千分位逗號與空白。空白是 0；
 * 不是整數時回傳 null（要不要接受由後端判斷，這裡只負責把字串變成數字）。
 */
export function parseAmount(text: string): number | null {
  const s = text.normalize("NFKC").replace(/[,\s]/g, "");
  if (!s) return 0;
  if (!/^-?\d+$/.test(s)) return null;
  const n = Number(s);
  return Number.isSafeInteger(n) ? n : null;
}

/** 臺北時區的今天（`YYYY-MM-DD`）。 */
export function todayTaipei(): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
}

/** 編輯中的一列傳票明細。金額保留使用者輸入的字串，送出前才換成整數元。 */
export interface EditLine {
  key: number;
  account_id: string | null;
  account_text: string;
  requires_party: boolean;
  party_kind: string;
  party_id: string | null;
  party_name: string | null;
  debit: string;
  credit: string;
  memo: string;
  invoice_no: string | null;
  due_date: string | null;
}

let seq = 0;

export function blankLine(): EditLine {
  return {
    key: ++seq,
    account_id: null,
    account_text: "",
    requires_party: false,
    party_kind: "customer",
    party_id: null,
    party_name: null,
    debit: "",
    credit: "",
    memo: "",
    invoice_no: null,
    due_date: null,
  };
}

/**
 * 傳票明細 → 編輯列。要不要選往來對象看科目表該科目的 `requires_party`（後端規則），
 * 不看這一列目前有沒有往來對象：手動完成的草稿常常就是缺了往來對象，要讓使用者補上。
 */
export function fromVoucherLines(lines: VoucherLineOut[], chart: readonly AccountOut[]): EditLine[] {
  const requires = new Map(chart.map((a) => [a.id, a.requires_party]));
  return lines.map((l) => ({
    key: ++seq,
    account_id: l.account.id,
    account_text: `${l.account.code} ${l.account.name}`,
    requires_party: requires.get(l.account.id) ?? false,
    party_kind: l.party?.kind ?? "customer",
    party_id: l.party?.id ?? null,
    party_name: l.party?.name ?? null,
    debit: l.debit ? yuan(l.debit) : "",
    credit: l.credit ? yuan(l.credit) : "",
    memo: l.memo ?? "",
    invoice_no: l.invoice_no,
    due_date: l.due_date,
  }));
}

export type LineIn = Record<string, unknown> & { account_id: string; debit: number; credit: number };

/**
 * 編輯中的明細 → 送給後端的 `lines`。完全空白的列略過；只檢查必填（科目、金額是整數），
 * 借貸平衡、科目能不能入帳等規則由後端判斷並回白話訊息。
 */
export function toLineIn(lines: EditLine[]): { lines: LineIn[] } | { error: string } {
  const out: LineIn[] = [];
  for (const [i, l] of lines.entries()) {
    const empty = !l.account_id && !l.debit.trim() && !l.credit.trim() && !l.memo.trim();
    if (empty) continue;
    if (!l.account_id) return { error: `第 ${i + 1} 列還沒選科目。` };
    const debit = parseAmount(l.debit);
    const credit = parseAmount(l.credit);
    if (debit === null || credit === null) return { error: `第 ${i + 1} 列的金額要填整數元，例如 21,000。` };
    const row: LineIn = { account_id: l.account_id, debit, credit };
    if (l.party_id) {
      row.party_kind = l.party_kind;
      row.party_id = l.party_id;
    }
    if (l.memo.trim()) row.memo = l.memo.trim();
    if (l.invoice_no) row.invoice_no = l.invoice_no;
    if (l.due_date) row.due_date = l.due_date;
    out.push(row);
  }
  if (out.length === 0) return { error: "請至少填一列明細。" };
  return { lines: out };
}
