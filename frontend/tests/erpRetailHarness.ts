import { vi } from "vitest";
import { flushPromises } from "@vue/test-utils";
import { PROD_HEALTH } from "./authHarness";
import { MODS, base } from "./erpDocHarness";
import { json } from "./overviewHarness";
import { C1, roleView } from "./prodHarness";

export { json };
export const ALL_MODS = [...MODS, "retail"];

/** 正式模式、擁有者，啟用進銷存與零售模組。 */
export function retailBase(over: Record<string, unknown> = {}, modules: string[] = ALL_MODS, role: Parameters<typeof roleView>[0] = "owner") {
  return base(role, {
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", modules),
    "/api/v1/inventory/warehouses": { items: [{ id: "w1", code: "W1", name: "中山店", kind: "store", nettable: true, archived_at: null }] },
    ...over,
  });
}

export const health = (over: Record<string, unknown> = {}) => ({ ...PROD_HEALTH, ...over });

/** 假 XHR：匯入上傳走 `upload()`，由測試決定何時、回什麼。 */
export class FakeXhr {
  static instances: FakeXhr[] = [];
  method = "";
  url = "";
  body: string | null = null;
  status = 0;
  responseText = "";
  upload: { onprogress: unknown; onload: (() => void) | null } = { onprogress: null, onload: null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  withCredentials = false;
  constructor() {
    FakeXhr.instances.push(this);
  }
  open(method: string, url: string): void {
    this.method = method;
    this.url = url;
  }
  setRequestHeader(): void {}
  getResponseHeader(): string | null {
    return null;
  }
  send(body: string): void {
    this.body = body;
  }
  respond(status: number, body: unknown): void {
    this.status = status;
    this.responseText = JSON.stringify(body);
    this.onload?.();
  }
}
export function installXhr(): void {
  FakeXhr.instances = [];
  vi.stubGlobal("XMLHttpRequest", FakeXhr);
}

/** 選檔並等上傳請求送出，回答 `{result: batchId}`。 */
export async function uploadFile(wrapper: { get: (s: string) => { element: Element; trigger: (e: string) => Promise<void> } }, batchId: string, name = "sales.csv"): Promise<FakeXhr> {
  const input = wrapper.get("[data-testid=import-file]");
  Object.defineProperty(input.element, "files", { value: [new File(["a,b\n1,2"], name, { type: "text/csv" })], configurable: true });
  await input.trigger("change");
  for (let i = 0; i < 60 && FakeXhr.instances.length === 0; i += 1) {
    await flushPromises();
    await new Promise((r) => setTimeout(r, 5));
  }
  const xhr = FakeXhr.instances[0];
  xhr.respond(200, { result: batchId, receipt: null, csrf: "csrf-view", version: 1, replayed: false });
  return xhr;
}

export const STORE_FIELDS = [
  { key: "date", label: "日期", required: true, type: "date", options: null },
  { key: "item_key", label: "商品（條碼或編號）", required: true, type: "text", options: null },
  { key: "qty", label: "數量", required: true, type: "number", options: null },
  { key: "amount", label: "含稅金額", required: true, type: "number", options: null },
  { key: "payment", label: "付款方式", required: false, type: "enum", options: [{ value: "cash", label: "現金" }, { value: "card", label: "信用卡" }, { value: "other", label: "其他" }] },
];

export function batchOut(over: Record<string, unknown> = {}) {
  return {
    id: "b1",
    kind: "store_sale",
    fields: STORE_FIELDS,
    status: "checked",
    file_name: "sales.csv",
    encoding: "utf-8",
    header_row: 0,
    headers: ["日期", "條碼", "數量", "含稅金額", "付款方式"],
    preview: [
      ["2026/11/04", "4710000000001", "2", "100", "現金"],
      ["2026/11/04", "4710000000002", "1", "50", "信用卡"],
    ],
    mapping: { date: 0, item_key: 1, qty: 2, amount: 3, payment: 4 },
    unmapped_required: [],
    enum_values: {},
    enum_unmapped: {},
    summary: { ok: 2, warning: 0, error: 0, existing: 0 },
    counts: { total: 2, skipped: 0 },
    rows: [],
    params: {},
    previous_upload: null,
    created_at: "2026-11-04T01:00:00Z",
    expires_at: "2026-11-11T01:00:00Z",
    commit_result: null,
    ...over,
  };
}
