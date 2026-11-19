import { get } from "../../api/client";
import type { DevApiKey, DevDeliveryPage, DevOptions, DevSummary, DevWebhook, MutationResult } from "../../api/types";

/**
 * 開發者頁的 HTTP 路徑（SP5 Task 5 的契約；選項是 R-25）。兩種模式用同一組路徑：正式模式需要
 * `developer:manage`，模擬模式（沙盒）以工作階段。讀取用 `get`；寫入一律經 `store.run`。
 * 建立金鑰、新增端點與輪換密鑰的回應帶 `reveal`（R-11），只在第一次執行時出現。
 */
const BASE = "/api/v1/developer";
const seg = (id: string | number) => encodeURIComponent(String(id));
export type WebhookVerb = "rotate-secret" | "disable" | "enable" | "test";

export const DEV_API = {
  options: `${BASE}/options`,
  summary: `${BASE}/summary`,
  keys: `${BASE}/keys`,
  keyRevoke: (id: string) => `${BASE}/keys/${seg(id)}/revoke`,
  webhooks: `${BASE}/webhooks`,
  webhookVerb: (id: string, verb: WebhookVerb) => `${BASE}/webhooks/${seg(id)}/${verb}`,
  deliveries: `${BASE}/deliveries`,
  redeliver: (id: string | number) => `${BASE}/deliveries/${seg(id)}/redeliver`,
} as const;

/** 公開串接文件頁（兩種模式都不需要登入）。 */
export const DOCS_PATH = "/developers";
/** 投遞紀錄每次讀幾筆。 */
export const DELIVERY_PAGE = 50;

function itemsOf<T>(res: { items?: T[] } | T[] | null | undefined): T[] {
  if (Array.isArray(res)) return res;
  return res?.items ?? [];
}

export async function fetchOptions(): Promise<DevOptions> {
  const res = await get<Partial<DevOptions>>(DEV_API.options);
  return { scopes: res.scopes ?? [], webhook_events: res.webhook_events ?? [], channel_accounts: res.channel_accounts ?? [], rotation_note: res.rotation_note ?? "" };
}

export function fetchSummary(): Promise<DevSummary> {
  return get(DEV_API.summary);
}

export async function fetchKeys(): Promise<DevApiKey[]> {
  return itemsOf(await get<{ items?: DevApiKey[] } | DevApiKey[]>(DEV_API.keys));
}

export async function fetchWebhooks(): Promise<DevWebhook[]> {
  return itemsOf(await get<{ items?: DevWebhook[] } | DevWebhook[]>(DEV_API.webhooks));
}

export async function fetchDeliveries(cursor: string | null = null): Promise<DevDeliveryPage> {
  const p = new URLSearchParams({ limit: String(DELIVERY_PAGE) });
  if (cursor) p.set("cursor", cursor);
  const res = await get<Partial<DevDeliveryPage>>(`${DEV_API.deliveries}?${p.toString()}`);
  return { items: res.items ?? [], next_cursor: res.next_cursor ?? null };
}

/** 清單上金鑰的寫法：前綴、`•••` 與末四碼（原文只在建立當下顯示一次）。 */
export function maskedKey(key: Pick<DevApiKey, "prefix" | "last4">): string {
  return `${key.prefix}_•••${key.last4}`;
}

/** 命令回應裡只回一次的值（R-11）；重送或沒有時是空字串。 */
export function revealed(res: MutationResult | null, field: "key" | "secret"): string {
  const value = res?.reveal?.[field];
  return typeof value === "string" ? value : "";
}

/** 多行或逗號分隔的輸入（IP 白名單、選店導回網域）轉成清單，去掉空白與空行。 */
export function listOf(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/** 後端名稱（`{value, label}`）；找不到時照原值顯示。 */
export function labelOf(options: { value: string; label: string }[], value: string): string {
  return options.find((o) => o.value === value)?.label ?? value;
}
