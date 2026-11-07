import { get } from "../../../api/client";
import { useWorkspaceStore } from "../../../stores/workspace";
import type { ConvertSpec } from "../../shared/production/docConfig";
import { DOC_PATHS } from "../../shared/production/routes";
import type { ExplodeResult } from "../../../api/types";

/** 製造的 HTTP 基底；單據的建立、修改、動作與作廢一律用 `docApi` 與 `DocWorkbench`。 */
export const MFG = "/api/v1/manufacturing";
export const BOMS = `${MFG}/boms`;
export const WORK_ORDERS = `${MFG}/work-orders`;
export const ISSUES = `${MFG}/issues`;
export const RETURNS = `${MFG}/returns`;
export const FG_RECEIPTS = `${MFG}/fg-receipts`;
export const MRP_RUNS = `${MFG}/mrp/runs`;
export const WIP_LEDGER = `${MFG}/wip-ledger`;
export const DAILY_REPORT = `${MFG}/daily-report`;

/** 依數量展開 BOM（多階），`qty` 以字串送出。 */
export function explode(itemId: string, qty: string): Promise<ExplodeResult> {
  const q = new URLSearchParams({ item_id: itemId, qty });
  return get<ExplodeResult>(`${BOMS}/explode?${q.toString()}`);
}

/**
 * BOM 的狀態動作（經 `store.run`，帶 `If-Match-Record`）。成功回傳結果的 BOM id（複製時是新版本）；
 * 失敗回傳 null，錯誤在 `store.lastError`（由頁面顯示後端訊息）。
 */
export async function bomVerb(id: string, verb: "activate" | "deactivate" | "copy", rowVersion: number): Promise<string | null> {
  const store = useWorkspaceStore();
  const res = await store.run<{ result: string | null }>("POST", `${BOMS}/${encodeURIComponent(id)}/${verb}`, {}, { localError: true, recordVersion: rowVersion });
  if (res === null) return null;
  return res.result ?? id;
}

/**
 * 由工單建立的下游單據（`create_actions` 的 `kind` → POST 目標與頁面）。按鈕文字取自後端；
 * 建立內容一律是 `{source_kind: "mfg_work_order", source_id}`，由後端帶入數量。
 */
function fromWorkOrder(kind: string, base: string): ConvertSpec {
  return { key: kind, label: "", base, path: DOC_PATHS[kind], body: (d) => ({ source_kind: "mfg_work_order", source_id: d.id }) };
}
export const WORK_ORDER_CREATES: Record<string, ConvertSpec> = {
  mfg_issue: fromWorkOrder("mfg_issue", ISSUES),
  mfg_material_return: fromWorkOrder("mfg_material_return", RETURNS),
  mfg_fg_receipt: fromWorkOrder("mfg_fg_receipt", FG_RECEIPTS),
};

/** 商品顯示文字：「編號 名稱」。 */
export function itemLabel(code: unknown, name: unknown): string {
  return [code, name].filter((x) => typeof x === "string" && x).join(" ");
}
