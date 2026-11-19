import { ApiError, get, postForBlob } from "../../../api/client";
import type { LogAccount, LogCarrier, LogConsignment, LogConsignmentPage, LogProvider, LogToShip } from "../../../api/types";

/**
 * 出貨頁與物流帳號精靈的 HTTP 路徑（SP5 Task 11 的契約；`batch`、`print` 是 Task 15 的契約，
 * 路徑與回應欄位見 task-16-report 的「T15 contract assumptions」）。讀取用 `get`；寫入一律經
 * `store.run`（列印回傳 HTML／PDF，用 `postForBlob`）。物流服務、業者、寄送方式與託運單狀態的名稱
 * 全部用後端輸出的 `*_label` 與 `label`，前端不另存對照表。
 */
const BASE = "/api/v1/logistics";
const seg = (id: string) => encodeURIComponent(id);

export const LOG_API = {
  accounts: `${BASE}/accounts`,
  credentials: (id: string) => `${BASE}/accounts/${seg(id)}/credentials`,
  pause: (id: string) => `${BASE}/accounts/${seg(id)}/pause`,
  resume: (id: string) => `${BASE}/accounts/${seg(id)}/resume`,
  carriers: `${BASE}/carriers`,
  providers: `${BASE}/providers`,
  toShip: (group: string) => `${BASE}/to-ship?group=${encodeURIComponent(group)}`,
  consignments: `${BASE}/consignments`,
  scan: `${BASE}/scan`,
  void: (id: string) => `${BASE}/consignments/${seg(id)}/void`,
  /** Task 15：`consignment.create_batch {channel_order_ids, logistics_account_id, service, sub_type?}`。 */
  batch: `${BASE}/consignments/batch`,
  /** Task 15：`POST …/consignments/print {ids}` → 供應商的 HTML 或 PDF。 */
  print: `${BASE}/consignments/print`,
} as const;

/** 託運單號檔案的匯入種類（Task 11，沿用檔案匯入框架；上傳參數 `{carrier}`）。 */
export const TRACKING_IMPORT_KIND = "logistics_tracking";

export const SHIPPING_PATH = "/erp/logistics/shipping";
export const ACCOUNT_WIZARD_PATH = "/erp/logistics/accounts/new";

/** 建立寄件單之後多久讀一次進度。 */
export const CREATE_POLL_MS = 2000;
/** 連續讀不到進度幾次就停（暫時性的錯誤才重試）。 */
export const POLL_FAILURES_MAX = 5;
/** 建立進度最多讀多久（之後停止自動更新，已建立的可以先列印）。 */
export const CREATE_POLL_DEADLINE_MS = 3 * 60 * 1000;
/** 一次最多建立幾張寄件單（Task 15 `BATCH_MAX`）。 */
export const BATCH_MAX = 100;
/** 讀託運單清單找這次建立的寄件單時，最多往後翻幾頁（每頁 50 筆）。 */
const PAGES_MAX = 20;

export async function fetchLogAccounts(): Promise<LogAccount[]> {
  const res = await get<{ items?: LogAccount[] }>(LOG_API.accounts);
  return res.items ?? [];
}

export async function fetchCarriers(): Promise<LogCarrier[]> {
  const res = await get<LogCarrier[] | null>(LOG_API.carriers);
  return Array.isArray(res) ? res : [];
}

export async function fetchProviders(): Promise<LogProvider[]> {
  const res = await get<LogProvider[] | null>(LOG_API.providers);
  return Array.isArray(res) ? res : [];
}

export async function fetchToShip(group: string): Promise<LogToShip[]> {
  const res = await get<{ items?: LogToShip[] }>(LOG_API.toShip(group));
  return res.items ?? [];
}

export async function fetchConsignments(group: string, cursor: string | null = null): Promise<LogConsignmentPage> {
  const p = new URLSearchParams({ group });
  if (cursor) p.set("cursor", cursor);
  const res = await get<Partial<LogConsignmentPage>>(`${LOG_API.consignments}?${p.toString()}`);
  return { items: res.items ?? [], next_cursor: res.next_cursor ?? null };
}

/** 找出指定的託運單（清單新到舊；這次建立的通常在第一頁，找齊或沒有下一頁就停）。 */
export async function findConsignments(group: string, ids: string[]): Promise<Map<string, LogConsignment>> {
  const want = new Set(ids);
  const found = new Map<string, LogConsignment>();
  let cursor: string | null = null;
  for (let page = 0; page < PAGES_MAX; page++) {
    const res = await fetchConsignments(group, cursor);
    for (const c of res.items) if (want.has(c.id)) found.set(c.id, c);
    if (found.size >= want.size || !res.next_cursor) break;
    cursor = res.next_cursor;
  }
  return found;
}

/** 讀進度時的錯誤是不是暫時的（網路、伺服器、請求太頻繁 429）：是就繼續重試，其他 4xx 立刻停。 */
export function transient(err: unknown): boolean {
  if (!(err instanceof ApiError)) return true;
  return err.status === 0 || err.status === 429 || err.status >= 500;
}

/** 門市的寫法：品牌用後端業者名稱（`carriers` 的 `label`），名稱沒有時用代號。 */
export function storeText(store: { brand: string | null; store_id: string | null; store_name: string | null } | null, carriers: LogCarrier[]): string {
  if (!store) return "";
  const brand = store.brand ? (carriers.find((c) => c.carrier === store.brand)?.label ?? store.brand) : "";
  return `${brand}${store.store_name ?? store.store_id ?? ""}`.trim();
}

/** 字串跳脫成 HTML 屬性值（放進 `srcdoc`）。 */
function attr(text: string): string {
  return text.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/**
 * 把列印標籤的內容放進已經開好的新分頁。HTML 是物流商產生的頁面：放進 `sandbox` 的 iframe（沒有
 * `allow-same-origin`，頁面裡的程式碰不到本系統的登入狀態），外層頁面本身沒有程式碼；PDF 直接開。
 */
export function showLabel(win: Window, blob: Blob, type: string): Promise<void> {
  const html = type.toLowerCase().includes("html") || blob.type.toLowerCase().includes("html");
  const done = (content: Blob) => {
    const url = URL.createObjectURL(content);
    win.location.href = url;
    // 分頁載入後就不需要了；保留一分鐘讓瀏覽器讀完
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  };
  if (!html) {
    done(blob);
    return Promise.resolve();
  }
  return blob.text().then((text) => {
    const page =
      '<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><title>列印託運單標籤</title>' +
      "<style>html,body{margin:0;height:100%}iframe{border:0;width:100%;height:100%}</style></head><body>" +
      `<iframe sandbox="" title="託運單標籤" srcdoc="${attr(text)}"></iframe></body></html>`;
    done(new Blob([page], { type: "text/html" }));
  });
}

/**
 * 列印標籤：先開一個空白分頁（要在按下按鈕的當下開，瀏覽器才不會當成彈出視窗擋掉），再送出列印，
 * 拿到內容後顯示在那個分頁。失敗時關掉分頁並回傳錯誤訊息；成功回傳 null。
 */
export async function printLabels(ids: string[]): Promise<string | null> {
  const win = window.open("about:blank", "_blank");
  if (!win) return "瀏覽器擋下了新分頁，請允許這個網站開啟彈出視窗後再按一次。";
  try {
    win.opener = null;
  } catch {
    // 有些瀏覽器不允許改寫，沒關係
  }
  try {
    const { blob, type } = await postForBlob(LOG_API.print, { ids });
    await showLabel(win, blob, type);
    return null;
  } catch (err) {
    win.close();
    return err instanceof ApiError ? err.message : "列印失敗，請再試一次。";
  }
}

/** 一組可以一起列印的託運單（Task 15：同一個物流業者與寄送方式才能一起印，否則 422 `label_mixed`）。 */
export interface PrintGroup {
  key: string;
  title: string;
  ids: string[];
}

/** 一次列印最多幾張（Task 15 列印的上限，與建立相同）。 */
export const PRINT_MAX = 100;

/**
 * 依後端的 `carrier` + `service` 分組（名稱用後端的 `carrier_label`、`service_label`），保持原本的順序；
 * 每組超過 100 張時再分成幾批（每批一個按鈕、一個分頁），第 2 批起的 `key` 加上 `-批次`。
 */
export function printGroups(items: LogConsignment[]): PrintGroup[] {
  const groups = new Map<string, { title: string; ids: string[] }>();
  for (const c of items) {
    const key = `${c.carrier}-${c.service}`;
    let g = groups.get(key);
    if (!g) {
      g = { title: `${c.carrier_label}・${c.service_label}`, ids: [] };
      groups.set(key, g);
    }
    g.ids.push(c.id);
  }
  const out: PrintGroup[] = [];
  for (const [key, g] of groups) {
    const batches = Math.ceil(g.ids.length / PRINT_MAX);
    for (let i = 0; i < batches; i++) {
      out.push({
        key: i === 0 ? key : `${key}-${i + 1}`,
        title: batches > 1 ? `${g.title}（第 ${i + 1} 批）` : g.title,
        ids: g.ids.slice(i * PRINT_MAX, (i + 1) * PRINT_MAX),
      });
    }
  }
  return out;
}

let beepUri: string | null = null;

/** 一聲短促的提示音（程式產生的 WAV，不另外下載檔案）。 */
function beep(): string {
  if (beepUri) return beepUri;
  const rate = 8000;
  const samples = Math.floor(rate * 0.12);
  const buf = new DataView(new ArrayBuffer(44 + samples));
  const text = (at: number, s: string) => [...s].forEach((ch, i) => buf.setUint8(at + i, ch.charCodeAt(0)));
  text(0, "RIFF");
  buf.setUint32(4, 36 + samples, true);
  text(8, "WAVEfmt ");
  buf.setUint32(16, 16, true);
  buf.setUint16(20, 1, true);
  buf.setUint16(22, 1, true);
  buf.setUint32(24, rate, true);
  buf.setUint32(28, rate, true);
  buf.setUint16(32, 1, true);
  buf.setUint16(34, 8, true);
  text(36, "data");
  buf.setUint32(40, samples, true);
  for (let i = 0; i < samples; i++) buf.setUint8(44 + i, 128 + Math.round(60 * Math.sin((2 * Math.PI * 1200 * i) / rate)));
  let bin = "";
  for (let i = 0; i < buf.byteLength; i++) bin += String.fromCharCode(buf.getUint8(i));
  beepUri = `data:audio/wav;base64,${btoa(bin)}`;
  return beepUri;
}

/** 播放成功提示音；瀏覽器不允許或沒有音效時靜默。 */
export function playOk(): void {
  try {
    const audio = new Audio(beep());
    const played = audio.play();
    if (played && typeof played.catch === "function") played.catch(() => undefined);
  } catch {
    // 沒有音效也不影響刷單號
  }
}
