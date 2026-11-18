import { get } from "../../api/client";
import type { SettlementSummary } from "../../api/types";

/**
 * 撥款報表上傳的 HTTP 路徑（SP5 Task 14 的契約）。上傳不必先選平台（後端辨識）；確認與略過列沿用
 * 檔案匯入框架（`import.payout_<平台>_<報表>.*`，`recon:write`）。名稱、狀態與說明全部用後端的
 * `*_label`、`headline`、`notices` 與每列的 `message`，前端不另存對照表。
 */
const BASE = "/api/v1/settlement-inbox/imports";
const seg = (id: string) => encodeURIComponent(id);

export const SETTLEMENT_API = {
  imports: BASE,
  summary: (batchId: string) => `${BASE}/${seg(batchId)}/summary`,
  /** 框架的批次（每列的等級與白話 `message`，用來列出要略過或修正的列）。 */
  batch: (batchId: string) => `/api/v1/imports/batches/${seg(batchId)}`,
  confirm: (batchId: string) => `/api/v1/imports/batches/${seg(batchId)}/confirm`,
  skip: (batchId: string) => `/api/v1/imports/batches/${seg(batchId)}/skip`,
} as const;

/** 訂單報表要上傳的地方（通路頁）。 */
export const CHANNELS_PATH = "/erp/channels";

/** 框架批次裡的一列（只用到畫面需要的欄位）。 */
export interface SettlementBatchRow {
  row_no: number;
  level: string | null;
  skipped: boolean;
  message?: string | null;
}

export function fetchSettlementSummary(batchId: string): Promise<SettlementSummary> {
  return get<SettlementSummary>(SETTLEMENT_API.summary(batchId));
}

/** 不能匯入的列（`error`，還沒略過）：要略過或修正檔案才能確認。 */
export async function fetchProblemRows(batchId: string): Promise<SettlementBatchRow[]> {
  const res = await get<{ rows?: SettlementBatchRow[] }>(SETTLEMENT_API.batch(batchId));
  return (res.rows ?? []).filter((r) => r.level === "error" && !r.skipped);
}
