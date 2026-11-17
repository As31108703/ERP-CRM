import { get } from "../../../../api/client";
import type { BookOut, ClosingPeriodOut, DashboardOut, DrillOut, MonthCloseOut, ReportDrill, ReportOut } from "../../../../api/types";
import { type AccOption, ACC_API } from "./accountingApi";
import { todayTaipei, yuan } from "./voucherApi";

/** 帳簿、報表、追查、老闆看板與月結的 API 路徑（Task 12、13 的 HTTP 契約）。寫入一律經 `store.run`。 */
const BASE = "/api/v1/accounting";
export const LEDGER_API = {
  book: (kind: BookKind) => `${BASE}/books/${kind}`,
  report: (kind: ReportKind) => `${BASE}/reports/${kind}`,
  drill: `${BASE}/reports/drill`,
  dashboard: `${BASE}/dashboard`,
  closing: `${BASE}/closing`,
  month: (yyyymm: string) => `${BASE}/closing/${encodeURIComponent(yyyymm)}`,
  monthAction: (yyyymm: string, verb: "lock" | "reopen" | "ack") => `${BASE}/closing/${encodeURIComponent(yyyymm)}/${verb}`,
  /** 傳票明細 CSV（給記帳士的軟體）：`encoding` 是 `utf-8-sig` 或 `cp950`（Big5）。 */
  vouchersCsv: (from: string, to: string, encoding: "utf-8-sig" | "cp950") =>
    `${BASE}/exports/vouchers.csv?${new URLSearchParams({ from, to, encoding }).toString()}`,
  /** 科目餘額表 Excel（給記帳士）：起訖期別都是 `YYYYMM`。 */
  accountBalancesXlsx: (periodFrom: string, periodTo: string) =>
    `${BASE}/exports/account-balances.xlsx?${new URLSearchParams({ period_from: periodFrom, period_to: periodTo }).toString()}`,
} as const;

export const BOOK_KINDS = ["journal", "general", "subsidiary"] as const;
export type BookKind = (typeof BOOK_KINDS)[number];
export const REPORT_KINDS = ["trial-balance", "income", "balance-sheet", "equity"] as const;
export type ReportKind = (typeof REPORT_KINDS)[number];

/** 查詢條件（依序放進網址；空值不放）。 */
export type Query = [string, string | null | undefined][];

export function queryString(q: Query, format?: "xlsx" | "pdf"): string {
  const p = new URLSearchParams();
  for (const [k, v] of q) if (typeof v === "string" && v) p.set(k, v);
  if (format) p.set("format", format);
  return p.toString();
}

export function withQuery(path: string, q: Query, format?: "xlsx" | "pdf"): string {
  const qs = queryString(q, format);
  return qs ? `${path}?${qs}` : path;
}

export function fetchBook(kind: BookKind, q: Query): Promise<BookOut> {
  return get(withQuery(LEDGER_API.book(kind), q));
}

export function fetchReport(kind: ReportKind, q: Query): Promise<ReportOut> {
  return get(withQuery(LEDGER_API.report(kind), q));
}

export function drillQuery(d: ReportDrill): Query {
  return [
    ["account_ids", d.account_ids.join(",")],
    ["from", d.period_from],
    ["to", d.period_to],
    ["party_kind", d.party_kind ?? null],
    ["party_id", d.party_id ?? null],
  ];
}

export function fetchDrill(d: ReportDrill): Promise<DrillOut> {
  return get(withQuery(LEDGER_API.drill, drillQuery(d)));
}

export function fetchDashboard(): Promise<DashboardOut> {
  return get(LEDGER_API.dashboard);
}

/** 月份清單（後端回陣列）。 */
export function fetchClosing(): Promise<ClosingPeriodOut[]> {
  return get(LEDGER_API.closing);
}

export function fetchMonth(yyyymm: string): Promise<MonthCloseOut> {
  return get(LEDGER_API.month(yyyymm));
}

/** 臺北的本月（`YYYYMM`）。 */
export function thisMonth(): string {
  return todayTaipei().slice(0, 7).replace("-", "");
}

/** `<input type="month">` 的值（`YYYY-MM`）↔ 後端的期間（`YYYYMM`）。 */
export function toPeriod(month: string): string {
  return month.replace("-", "");
}
export function toMonthInput(period: string): string {
  return /^\d{6}$/.test(period) ? `${period.slice(0, 4)}-${period.slice(4)}` : "";
}

/** ISO 時間 → 臺北的日期（`YYYY-MM-DD`）；後端用哪個時區送都一樣。讀不懂時回空字串。 */
export function taipeiDate(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit" }).format(d);
}

/** 金額欄位顯示：整數元加千分位；不是數字的照原文。 */
export function cellText(v: string | number | null | undefined, numeric: boolean): string {
  if (v === null || v === undefined || v === "") return "";
  return numeric && typeof v === "number" ? yuan(v) : String(v);
}

/** 匯出檔名：報表名稱加期間（去掉檔名不能用的字元）。 */
export function exportName(title: string, periodLabel: string, format: "xlsx" | "pdf"): string {
  const name = [title, periodLabel].filter(Boolean).join("_").replace(/[\\/:*?"<>|\s]+/g, "_");
  return `${name || "報表"}.${format}`;
}

/** 試算表的計算方式（本期發生額、累計餘額），名稱是後端定義（`/erp/options`）。 */
export async function fetchTrialBalanceBases(): Promise<AccOption[]> {
  const res = await get<{ trial_balance_bases?: AccOption[] }>(ACC_API.options);
  return res.trial_balance_bases ?? [];
}

/** 看板的一張卡片：大數字、標題與一句話都來自後端輸出。 */
export interface DashboardCard {
  key: string;
  title: string;
  amount: number;
  sentence: string;
  tentative: boolean;
}

/** 依後端有給的數字排成卡片（順序：營收、毛利、現金與銀行、應收、應付）；沒給的就沒有那張卡片。 */
export function dashboardCards(d: DashboardOut): DashboardCard[] {
  const card = (key: string, amount: number | undefined, tentative = false): DashboardCard | null =>
    typeof amount === "number" ? { key, title: d.labels?.[key] ?? "", amount, sentence: d.sentences?.[key] ?? "", tentative } : null;
  return [
    card("revenue_month", d.revenue_month),
    card("gross_margin", d.gross_margin?.amount, d.gross_margin?.final === false),
    card("cash_and_bank", d.cash_and_bank),
    card("receivable", d.receivable?.total),
    card("payable", d.payable?.total),
  ].filter((c): c is DashboardCard => c !== null);
}
