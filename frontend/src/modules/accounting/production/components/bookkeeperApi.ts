import { get } from "../../../../api/client";
import type {
  AccReminder,
  AccYearItem,
  AccYearOut,
  ArchivesOut,
  InputDocsOut,
  InputImportOut,
  QuestionOut,
  RecurringOut,
  ReviewOut,
  VatPeriodListItem,
  VatPeriodOut,
} from "../../../../api/types";

/**
 * 營業稅、進項發票、傳票確認、詢問、年結、封存與定期傳票的 API 路徑（Task 18–21 的 HTTP 契約）。
 * 寫入一律經 `store.run`；按鈕只照後端給的 `actions`。
 */
const BASE = "/api/v1/accounting";
const enc = encodeURIComponent;

export const BK_API = {
  vatPeriods: `${BASE}/vat-periods`,
  vatPeriod: (period: string) => `${BASE}/vat-periods/${enc(period)}`,
  /** `prepare`、`mark_filed`、`reopen`：動詞原樣接在路徑後面。 */
  vatAction: (period: string, verb: string) => `${BASE}/vat-periods/${enc(period)}/${enc(verb)}`,
  inputDocs: (vatPeriod: string) => `${BASE}/input-docs?vat_period=${enc(vatPeriod)}`,
  inputImport: (vatPeriod: string) => `${BASE}/vat/input-import?vat_period=${enc(vatPeriod)}`,
  /** `link_receipt {receipt_id}`、`reject {reason}`。 */
  inputImportRow: (rowId: string, verb: string) => `${BASE}/vat/input-import/rows/${enc(rowId)}/${enc(verb)}`,
  review: (period: string) => `${BASE}/review?period=${enc(period)}`,
  reviewConfirm: `${BASE}/review`,
  questions: `${BASE}/questions`,
  openQuestions: `${BASE}/questions?status=open`,
  questionReply: (id: string) => `${BASE}/questions/${enc(id)}/reply`,
  reminders: `${BASE}/reminders`,
  years: `${BASE}/years`,
  year: (fy: string | number) => `${BASE}/years/${enc(String(fy))}`,
  yearAction: (fy: string | number, verb: string) => `${BASE}/years/${enc(String(fy))}/${enc(verb)}`,
  yearArchive: (fy: string | number) => `${BASE}/years/${enc(String(fy))}/archive.zip`,
  archives: `${BASE}/archives`,
  manual: `${BASE}/archives/manual.pdf`,
  exportAll: `${BASE}/archives/export-all`,
  exportDownload: (id: string) => `${BASE}/archives/exports/${enc(id)}`,
  recurring: `${BASE}/recurring`,
  recurringOne: (id: string) => `${BASE}/recurring/${enc(id)}`,
  recurringAction: (id: string, verb: string) => `${BASE}/recurring/${enc(id)}/${enc(verb)}`,
} as const;

/** 陣列或 `{items}` 都接受。 */
function listOf<T>(res: T[] | { items?: T[] }): T[] {
  return Array.isArray(res) ? res : (res.items ?? []);
}

export async function fetchVatPeriods(): Promise<VatPeriodListItem[]> {
  return listOf(await get<VatPeriodListItem[] | { items?: VatPeriodListItem[] }>(BK_API.vatPeriods));
}

export function fetchVatPeriod(period: string): Promise<VatPeriodOut> {
  return get(BK_API.vatPeriod(period));
}

export function fetchInputDocs(vatPeriod: string): Promise<InputDocsOut> {
  return get(BK_API.inputDocs(vatPeriod));
}

export function fetchInputImport(vatPeriod: string): Promise<InputImportOut> {
  return get(BK_API.inputImport(vatPeriod));
}

export function fetchReview(period: string): Promise<ReviewOut> {
  return get(BK_API.review(period));
}

export async function fetchOpenQuestions(): Promise<QuestionOut[]> {
  return listOf(await get<QuestionOut[] | { items?: QuestionOut[] }>(BK_API.openQuestions));
}

export async function fetchReminders(): Promise<AccReminder[]> {
  return listOf(await get<AccReminder[] | { items?: AccReminder[] }>(BK_API.reminders));
}

export async function fetchYears(): Promise<AccYearItem[]> {
  return listOf(await get<AccYearItem[] | { items?: AccYearItem[] }>(BK_API.years));
}

export function fetchYear(fy: string | number): Promise<AccYearOut> {
  return get(BK_API.year(fy));
}

export function fetchArchives(): Promise<ArchivesOut> {
  return get(BK_API.archives);
}

export function fetchRecurring(): Promise<RecurringOut> {
  return get(BK_API.recurring);
}

/** `YYYY-MM-DD` → 「1 月 15 日」；讀不懂時照原文。 */
export function monthDay(date: string): string {
  const m = /^\d{4}-(\d{2})-(\d{2})$/.exec(date);
  return m ? `${Number(m[1])} 月 ${Number(m[2])} 日` : date;
}

/** `YYYYMM` → 「11 月」；讀不懂時照原文。 */
export function monthOf(period: string): string {
  return /^\d{6}$/.test(period) ? `${Number(period.slice(4))} 月` : period;
}

/** 保存年限的一句話：「憑證保存至 2030-12-31、帳簿保存至 2035-12-31」。 */
export function retentionText(r: { vouchers_until: string; books_until: string } | null | undefined): string {
  return r ? `憑證保存至 ${r.vouchers_until}、帳簿保存至 ${r.books_until}` : "";
}

/** 依動詞找後端給的按鈕。 */
export function actionOf<T extends { verb: string }>(actions: T[] | null | undefined, verb: string): T | null {
  return actions?.find((a) => a.verb === verb) ?? null;
}
