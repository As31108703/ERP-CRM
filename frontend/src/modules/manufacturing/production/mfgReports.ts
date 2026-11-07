import { get } from "../../../api/client";
import type { DailyMaterial, DailyReport, WipLedgerRow } from "../../../api/types";
import { fmtQty } from "../../shared/production/qty";
import { ledgerQuery as reportQuery } from "../../costing/production/ledger";
import { DAILY_REPORT, WIP_LEDGER } from "./mfgApi";

/** 在製品明細帳與生產日報表的查詢、匯出網址與共用顯示。 */


const pad = (n: number): string => String(n).padStart(2, "0");
/** 本機時區的今天（YYYY-MM-DD）。 */
export function todayIso(d = new Date()): string {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}
/** 本機時區的本月（YYYYMM）與今年一月。 */
export function thisMonth(d = new Date()): string {
  return `${d.getFullYear()}${pad(d.getMonth() + 1)}`;
}
export function januaryOf(d = new Date()): string {
  return `${d.getFullYear()}01`;
}

/**
 * 查詢區間的起訖檢查：兩邊都有值而「從」晚於「到」時回傳說明，否則空字串。
 * 日期（YYYY-MM-DD）與月份（YYYYMM）都是固定寬度，字串比較即是先後比較。
 */
export function rangeError(from: string, to: string): string {
  return from && to && from > to ? "「從」不能晚於「到」，請調整查詢區間。" : "";
}

/** 查詢字串與存貨明細帳共用同一個做法。 */
export { reportQuery };

export interface WipQuery { from: string; to: string; work_order_id: string }
/** 在製品明細帳：列與後端的欄位說明（`footnote`，頁面與列印版照原文顯示）。 */
export interface WipLedger { rows: WipLedgerRow[]; footnote: string | null }
export async function fetchWipLedger(q: WipQuery): Promise<WipLedger> {
  const res = await get<{ rows?: WipLedgerRow[]; footnote?: string | null }>(`${WIP_LEDGER}?${reportQuery({ ...q }, "json")}`);
  return { rows: res.rows ?? [], footnote: res.footnote ?? null };
}
export const wipXlsxUrl = (q: WipQuery): string => `${WIP_LEDGER}?${reportQuery({ ...q }, "xlsx")}`;

export interface DailyQuery { from: string; to: string }
export async function fetchDailyReport(q: DailyQuery): Promise<DailyReport> {
  const res = await get<Partial<DailyReport>>(`${DAILY_REPORT}?${reportQuery({ ...q }, "json")}`);
  return { days: res.days ?? [], footnote: res.footnote ?? null };
}
export const dailyXlsxUrl = (q: DailyQuery): string => `${DAILY_REPORT}?${reportQuery({ ...q }, "xlsx")}`;

/** 「鋼料 20 公斤、螺絲 4 個」。 */
export function materialsText(list: DailyMaterial[] | null | undefined): string {
  return (list ?? []).map((m) => `${m.name} ${fmtQty(String(m.qty))}${m.unit ? ` ${m.unit}` : ""}`).join("、");
}
