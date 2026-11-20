import { get } from "../../../api/client";
import type { ChnAccount, ChnEnvironment, ChnImportSummary, ChnOrderDetail, ChnOrderPage, ChnPlatform, ItemOut, Page } from "../../../api/types";

/**
 * 通路頁的 HTTP 路徑（SP5 Task 3、6、7 的契約）。讀取用 `get`；寫入一律經 `store.run`。
 * 名稱（平台、狀態、待處理、報表種類）全部用後端輸出的 `*_label`、`attention_text`，前端不另存對照表。
 */
const BASE = "/api/v1/channels";
const seg = (id: string) => encodeURIComponent(id);

export const CHN_API = {
  accounts: `${BASE}/accounts`,
  platforms: `${BASE}/platforms`,
  environment: `${BASE}/environment`,
  orders: `${BASE}/orders`,
  attentionCount: `${BASE}/attention/count`,
  order: (id: string) => `${BASE}/orders/${seg(id)}`,
  rematch: (id: string) => `${BASE}/orders/${seg(id)}/rematch`,
  resolve: (id: string) => `${BASE}/orders/${seg(id)}/resolve`,
  connection: (id: string) => `${BASE}/accounts/${seg(id)}/connection`,
  credentials: (id: string) => `${BASE}/accounts/${seg(id)}/credentials`,
  pause: (id: string) => `${BASE}/accounts/${seg(id)}/pause`,
  resume: (id: string) => `${BASE}/accounts/${seg(id)}/resume`,
  imports: `${BASE}/imports`,
  summary: (batchId: string) => `${BASE}/imports/${seg(batchId)}/summary`,
  /** 確認與略過列沿用檔案匯入框架（`import.channel_orders_<平台>.*`）。 */
  confirm: (batchId: string) => `/api/v1/imports/batches/${seg(batchId)}/confirm`,
  skip: (batchId: string) => `/api/v1/imports/batches/${seg(batchId)}/skip`,
  /** 子專案 2 的通路帳號主檔（`channel_account.create`）。 */
  salesAccounts: "/api/v1/sales/channel-accounts",
  /** 子專案 4 的通路發票模式。 */
  channelModes: "/api/v1/einvoice/channel-modes",
} as const;

/** 通路頁、訂單詳情與連線精靈的網址。 */
export const CHANNELS_PATH = "/erp/channels";
export const orderPath = (id: string): string => `${CHANNELS_PATH}/orders/${seg(id)}`;
export const connectPath = (kind?: string): string => `${CHANNELS_PATH}/connect${kind ? `/${seg(kind)}` : ""}`;
/** 撥款報表要上傳的地方（會計模組的撥款對帳頁）。 */
export const PAYOUTS_PATH = "/erp/accounting/payouts";

/** 檔案大小上限：與後端檔案匯入框架相同（20 MB，以 base64 送出前檢查）。 */
export const MAX_FILE_BYTES = 20 * 1024 * 1024;
/** 訂單清單每次讀幾筆。 */
export const ORDER_PAGE = 50;
/** 確認匯入後多久讀一次進度。 */
export const PROGRESS_POLL_MS = 2000;
/** 確認匯入後最多自動讀多久的進度（之後停止自動更新，背景仍會繼續寫入）。 */
export const PROGRESS_POLL_DEADLINE_MS = 3 * 60 * 1000;

export async function fetchAccounts(): Promise<ChnAccount[]> {
  const res = await get<{ items?: ChnAccount[] }>(CHN_API.accounts);
  return res.items ?? [];
}

export async function fetchPlatforms(): Promise<ChnPlatform[]> {
  const res = await get<ChnPlatform[] | null>(CHN_API.platforms);
  return Array.isArray(res) ? res : [];
}

export function fetchEnvironment(): Promise<ChnEnvironment> {
  return get<ChnEnvironment>(CHN_API.environment);
}

/** 訂單清單；`attention: "any"` 是「有待處理」（Task 6 的約定）。 */
export async function fetchOrders(params: { attention?: string; channel_account_id?: string; q?: string; cursor?: string | null } = {}): Promise<ChnOrderPage> {
  const p = new URLSearchParams({ limit: String(ORDER_PAGE) });
  for (const [k, v] of Object.entries(params)) if (v) p.set(k, v);
  const res = await get<Partial<ChnOrderPage>>(`${CHN_API.orders}?${p.toString()}`);
  return { items: res.items ?? [], next_cursor: res.next_cursor ?? null };
}

export function fetchOrder(id: string): Promise<ChnOrderDetail> {
  return get<ChnOrderDetail>(CHN_API.order(id));
}

export function fetchSummary(batchId: string): Promise<ChnImportSummary> {
  return get<ChnImportSummary>(CHN_API.summary(batchId));
}

/** 用品名（或編號、條碼）搜尋本系統商品：只讀，不送出任何對應。 */
export async function searchItems(text: string): Promise<ItemOut[]> {
  const page = await get<Page<ItemOut>>(`/api/v1/inventory/items?q=${encodeURIComponent(text)}&limit=10`);
  return (page.items ?? []).filter((i) => !i.archived_at);
}

/** 檔案讀成 base64（不含 data URL 前綴）。 */
export function readBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",").slice(1).join(","));
    r.onerror = () => reject(new Error("read"));
    r.readAsDataURL(file);
  });
}

const PARTS = (iso: string, opts: Intl.DateTimeFormatOptions) => new Intl.DateTimeFormat("en-US", { timeZone: "Asia/Taipei", hour12: false, ...opts }).formatToParts(new Date(iso));

/** 臺灣時間的短寫法（例如 `11/03 14:20`，月日補 0，與其他日期一致），用在「這份檔案在 11/03 14:20 由王小明匯入過」。 */
export function shortTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const parts = PARTS(iso, { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  const v = (t: string) => parts.find((p) => p.type === t)?.value ?? "";
  const hour = v("hour") === "24" ? "00" : v("hour");
  return `${v("month")}/${v("day")} ${hour}:${v("minute")}`;
}

/** 單價（整數分）換成元的寫法，例如 12050 → `120.5`。 */
export function centsText(cents: number): string {
  const whole = Math.trunc(cents / 100);
  const rest = Math.abs(cents % 100);
  const yuan = whole.toLocaleString("en-US");
  if (!rest) return yuan;
  return `${yuan}.${String(rest).padStart(2, "0").replace(/0$/, "")}`;
}

/**
 * 連線方式的一句說明（精靈「連線方式」這一步的產品文字，裁定 R-25 的 HELP 先例）。哪些選項可選與選項名稱
 * 都來自後端平台的 `connections: [{value, label}]`，卡片的名稱是後端的 `connection_label`；這裡只有說明句，
 * 沒有說明的選項照樣可以選。
 */
export const CONNECTION_HELP: Record<string, string> = {
  file: "從平台後台下載訂單報表，再拖到通路頁上傳。",
  api: "系統定時向平台抓新訂單與狀態，不用手動上傳。",
};

/** 最近一次同步或匯入的時間（兩個都有時取較晚的）。 */
export function latestActivity(a: { last_synced_at: string | null; last_import_at: string | null }): string | null {
  const times = [a.last_synced_at, a.last_import_at].filter((t): t is string => Boolean(t));
  if (!times.length) return null;
  return times.reduce((x, y) => (new Date(y).getTime() > new Date(x).getTime() ? y : x));
}
