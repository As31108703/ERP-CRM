import { get } from "../../../api/client";
import { formatDate } from "../../../lib/format";
import type { BillingBill, BillingPlan, BillingView, CompanyExportsView, SupportGrantsView } from "../../../api/types";
import { formatTwd } from "../../../lib/twd";

/**
 * 「方案與帳單」、完整資料匯出包與支援授權的 HTTP（後端 `billing/router.py`、`company_export/router.py`、
 * `support/router.py`）。讀取用 `get`；寫入一律經 `store.run`（命令管線）。狀態名稱、週期、模組名稱、
 * 說明句與錯誤訊息都由後端給，這裡不存任何代碼對照。
 */
export const BILLING_API = {
  billing: "/api/v1/billing",
  choosePlan: "/api/v1/billing/choose-plan",
  cancel: "/api/v1/billing/cancel",
  resume: "/api/v1/billing/resume",
  bills: "/api/v1/billing/bills",
  invoice: (billId: string) => `/api/v1/billing/bills/${encodeURIComponent(billId)}/invoice.pdf`,
  exportRequest: "/api/v1/company/export",
  exports: "/api/v1/company/exports",
  exportDownload: (id: string) => `/api/v1/company/export/${encodeURIComponent(id)}`,
  supportGrants: "/api/v1/company/support-grants",
  supportRevoke: (id: number) => `/api/v1/company/support-grants/${id}/revoke`,
} as const;

/** 下載的匯出包檔名（伺服器另有以統一編號命名的檔名；瀏覽器以這裡的名稱存檔）。 */
export const EXPORT_FILENAME = "完整資料匯出包.zip";

export const fetchBilling = (): Promise<BillingView> => get<BillingView>(BILLING_API.billing);
export const fetchBills = (): Promise<BillingBill[]> => get<BillingBill[]>(BILLING_API.bills);
export const fetchExports = (): Promise<CompanyExportsView> => get<CompanyExportsView>(BILLING_API.exports);
export const fetchSupportGrants = (): Promise<SupportGrantsView> => get<SupportGrantsView>(BILLING_API.supportGrants);

/** 方案的價格（年繳或月繳），整數元。 */
export function planPrice(plan: BillingPlan, cycle: string): number {
  return cycle === "yearly" ? plan.yearly_price : plan.monthly_price;
}

/** 加購一人的價格（年繳或月繳），整數元。 */
export function seatPrice(plan: BillingPlan, cycle: string): number {
  return cycle === "yearly" ? plan.extra_seat_yearly_price : plan.extra_seat_monthly_price;
}

/** 「NT$ 1,234」。 */
export function money(dollars: number | null | undefined): string {
  return typeof dollars === "number" && Number.isSafeInteger(dollars) ? formatTwd(dollars) : "—";
}

/** 日期的顯示（共用的 `formatDate`：「YYYY/MM/DD」，ISO 時間換成臺北日期）。 */
export const dayText = formatDate;

/** 檔案大小的白話寫法（KB／MB）。 */
export function sizeText(bytes: number | null | undefined): string {
  if (typeof bytes !== "number" || bytes < 0) return "";
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
