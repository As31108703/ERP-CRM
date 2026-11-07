import { get } from "../../../api/client";
import type { DailyMaterial, DailyReport, WipLedgerRow } from "../../../api/types";
import { fmtQty } from "../../shared/production/qty";
import { DAILY_REPORT, WIP_LEDGER } from "./mfgApi";

/** 在製品明細帳與生產日報表的查詢、匯出網址與共用顯示。 */

/** 生產日報表頁尾的說明（列印版也有）。 */
export const DAILY_REPORT_FOOTNOTE = "本報表欄位依一般實務設計，法定格式未查到明確規定。";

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

/** 空值不放進查詢字串；`format` 放最後。 */
export function reportQuery(q: Record<string, string>, format?: "json" | "xlsx"): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(q)) if (v) p.set(k, v);
  if (format) p.set("format", format);
  return p.toString();
}

export interface WipQuery { from: string; to: string; work_order_id: string }
export async function fetchWipLedger(q: WipQuery): Promise<WipLedgerRow[]> {
  const res = await get<{ rows?: WipLedgerRow[] }>(`${WIP_LEDGER}?${reportQuery({ ...q }, "json")}`);
  return res.rows ?? [];
}
export const wipXlsxUrl = (q: WipQuery): string => `${WIP_LEDGER}?${reportQuery({ ...q }, "xlsx")}`;

export interface DailyQuery { from: string; to: string }
export async function fetchDailyReport(q: DailyQuery): Promise<DailyReport> {
  const res = await get<Partial<DailyReport>>(`${DAILY_REPORT}?${reportQuery({ ...q }, "json")}`);
  return { days: res.days ?? [] };
}
export const dailyXlsxUrl = (q: DailyQuery): string => `${DAILY_REPORT}?${reportQuery({ ...q }, "xlsx")}`;

/** 「鋼料 20 公斤、螺絲 4 個」。 */
export function materialsText(list: DailyMaterial[] | null | undefined): string {
  return (list ?? []).map((m) => `${m.name} ${fmtQty(String(m.qty))}${m.unit ? ` ${m.unit}` : ""}`).join("、");
}
