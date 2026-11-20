import { get, preference } from "../../../api/client";
import type { EinvAttention, EinvBacklog, EinvChannelMode, EinvDetail, EinvListPage, EinvReminder, EinvResponsibility, EinvSettings, EinvStatusView, EinvSummary, EinvTracks, EinvVerify } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import type { CarrierTypeOption } from "../../shared/production/useErpOptions";

/**
 * 電子發票的 HTTP 路徑（SP4 Task 3、5、7、9、13 的契約）。讀取用 `get`；寫入（命令）一律經
 * `store.run`，帶發票或折讓 id 的命令要送 `If-Match-Record`（`row_version`）。
 */
const BASE = "/api/v1/einvoice";
const seg = (id: string) => encodeURIComponent(id);
export const EINV_API = {
  invoices: `${BASE}/invoices`,
  manualNotes: `${BASE}/manual-notes`,
  invoice: (id: string) => `${BASE}/invoices/${seg(id)}`,
  invoiceVerb: (id: string, verb: string) => `${BASE}/invoices/${seg(id)}/${verb}`,
  allowanceVerb: (id: string, verb: string) => `${BASE}/allowances/${seg(id)}/${verb}`,
  invoiceRetryVoid: (id: string) => `${BASE}/invoices/${seg(id)}/retry-void`,
  allowanceRetryVoid: (id: string) => `${BASE}/allowances/${seg(id)}/retry-void`,
  proofPdf: (id: string) => `${BASE}/invoices/${seg(id)}/proof.pdf`,
  attention: `${BASE}/attention`,
  bySource: `${BASE}/by-source`,
  responsibility: `${BASE}/responsibility`,
  verify: `${BASE}/verify`,
  summary: `${BASE}/summary`,
  settings: `${BASE}/settings`,
  credentials: (env: "test" | "live") => `${BASE}/credentials/${env}`,
  testConnection: `${BASE}/settings/test-connection`,
  trials: `${BASE}/trials`,
  trialVoid: (id: string) => `${BASE}/trials/${seg(id)}/void`,
  settingsVerb: (verb: "activate" | "suspend" | "resume") => `${BASE}/settings/${verb}`,
  backlog: `${BASE}/backlog`,
  backlogRelease: `${BASE}/backlog/release`,
  backlogStoreSales: `${BASE}/backlog/store-sales`,
  tracks: `${BASE}/tracks`,
  tracksSync: `${BASE}/tracks/sync`,
  channelModes: `${BASE}/channel-modes`,
  external: `${BASE}/external`,
  rebuildDraft: (requestId: number) => `${BASE}/platform-requests/${requestId}/rebuild-draft`,
  reminders: `${BASE}/platform-reminders`,
} as const;

/** 電子發票的頁面。 */
export const SETUP_PATH = "/erp/einvoice/setup";
export const INVOICES_PATH = "/erp/einvoice/invoices";
export const ATTENTION_PATH = "/erp/einvoice/invoices?tab=attention";
export const TRACKS_PATH = "/erp/einvoice/tracks";
export const CHANNEL_MODES_PATH = "/erp/einvoice/channel-modes";
export const EXTERNAL_PATH = "/erp/einvoice/external";
export const invoicePath = (id: string) => `${INVOICES_PATH}/${seg(id)}`;

function qs(params: Record<string, string | null | undefined>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") p.set(k, v);
  const s = p.toString();
  return s ? `?${s}` : "";
}

export interface InvoiceQuery {
  /** 期別（例如 `11512`）；不給時後端用本期。 */
  period?: string;
  /** 營業稅期（例如按月申報的 `11511`，後端依公司的申報週期解讀）；與 `period` 擇一。 */
  vat_period?: string;
  q?: string;
  cursor?: string | null;
}

export function fetchInvoices(query: InvoiceQuery): Promise<EinvListPage> {
  return get(`${EINV_API.invoices}${qs({ period: query.vat_period ? undefined : query.period, vat_period: query.vat_period, q: query.q?.trim(), cursor: query.cursor ?? undefined })}`);
}

export function fetchInvoice(id: string): Promise<EinvDetail> {
  return get(EINV_API.invoice(id));
}

export async function fetchAttention(): Promise<EinvAttention> {
  const res = await get<Partial<EinvAttention>>(EINV_API.attention);
  const items = res.items ?? [];
  return { items, count: res.count ?? items.length };
}

export async function fetchBySource(sourceKind: string, sourceId: string): Promise<EinvStatusView[]> {
  const res = await get<{ items?: EinvStatusView[] }>(`${EINV_API.bySource}${qs({ source_kind: sourceKind, source_id: sourceId })}`);
  return res.items ?? [];
}

export function fetchSummary(): Promise<EinvSummary> {
  return get(EINV_API.summary);
}

export function fetchSettings(): Promise<EinvSettings> {
  return get(EINV_API.settings);
}

export interface BacklogCursors {
  requests?: string | null;
  invoices?: string | null;
}

export function fetchBacklog(cursors: BacklogCursors = {}): Promise<EinvBacklog> {
  return get(`${EINV_API.backlog}${qs({ requests_cursor: cursors.requests, invoices_cursor: cursors.invoices })}`);
}

export function fetchTracks(): Promise<EinvTracks> {
  return get(EINV_API.tracks);
}

export async function fetchChannelModes(): Promise<EinvChannelMode[]> {
  const res = await get<{ items?: EinvChannelMode[] }>(EINV_API.channelModes);
  return res.items ?? [];
}

export async function fetchReminders(): Promise<EinvReminder[]> {
  const res = await get<{ items?: EinvReminder[] }>(`${EINV_API.reminders}?status=open`);
  return res.items ?? [];
}

export function fetchResponsibility(channelAccountId: string, at?: string | null): Promise<EinvResponsibility> {
  return get(`${EINV_API.responsibility}${qs({ channel_account_id: channelAccountId, at })}`);
}

/** 驗證手機條碼或捐贈碼：不是命令，不存未確認的操作（只帶 csrf 與公司）。 */
export function verifyCode(kind: string, code: string): Promise<EinvVerify> {
  return preference("POST", EINV_API.verify, { kind, code });
}

/** 下載 B2B 證明聯；回傳 null 表示成功，否則是後端的錯誤訊息。 */
export function downloadProof(id: string, number: string | null): Promise<string | null> {
  return downloadFile(EINV_API.proofPdf(id), `${number ?? "發票"}-證明聯.pdf`);
}


/**
 * 消費者選項（載具、捐贈碼、紙本）。載具類別的選項、名稱、號碼格式（`pattern`）與要不要問加值中心
 * （`verify`）都來自後端（`/erp/options` 的 `einvoice_carrier_types`），前端不存代碼。
 * 捐贈碼是 3 到 7 位數字（與後端 `request_mapping` 相同）。
 */
export const LOVE_CODE_RE = /^\d{3,7}$/;
export const MSG_LOVE_FORMAT = "捐贈碼是 3 到 7 位數字";

/** 載具號碼的格式問題（照後端的 `pattern`）；沒有問題或後端沒給格式時回 null。 */
export function carrierFormatProblem(type: CarrierTypeOption | undefined, code: string): string | null {
  if (!type?.pattern || !code) return null;
  let re: RegExp;
  try {
    re = new RegExp(type.pattern);
  } catch {
    return null;
  }
  return re.test(code) ? null : `${type.label}的號碼格式不正確，請再確認一次。`;
}

/**
 * 這種載具要不要填號碼：後端有號碼格式（`pattern`）或要向加值中心驗證號碼（`verify`）時才有號碼；
 * 兩個都沒有（例如加值中心會員載具）就沒有號碼欄。
 */
export function carrierHasNumber(type: CarrierTypeOption | undefined): boolean {
  return Boolean(type?.pattern || type?.verify);
}

export interface ConsumerValues {
  /** 載具類別（後端選項的 `value`）；空字串表示不用載具。 */
  carrier_type: string;
  carrier_id: string;
  npoban: string;
  want_paper: boolean;
  buyer_name: string;
  buyer_address: string;
}

export function emptyConsumer(): ConsumerValues {
  return { carrier_type: "", carrier_id: "", npoban: "", want_paper: false, buyer_name: "", buyer_address: "" };
}

/** 消費者選項的格式問題（送出前擋下）；沒有問題回 null。`types` 是後端的載具類別選項。 */
export function consumerProblem(v: ConsumerValues, types: CarrierTypeOption[]): string | null {
  const carrier = v.carrier_id.trim();
  const love = v.npoban.trim();
  if (carrier && !v.carrier_type) return "請選擇載具類別";
  const format = carrierFormatProblem(types.find((t) => t.value === v.carrier_type), carrier);
  if (format) return format;
  if (love && !LOVE_CODE_RE.test(love)) return MSG_LOVE_FORMAT;
  if ((v.carrier_type || carrier) && love) return "載具與捐贈碼只能擇一";
  return null;
}

/** 消費者選項 → 開立或更正的欄位（只放有填的）。 */
export function consumerBody(v: ConsumerValues): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  const carrier = v.carrier_id.trim();
  if (v.carrier_type) {
    out.carrier_type = v.carrier_type;
    if (carrier) out.carrier_id = carrier;
  }
  if (v.npoban.trim()) out.npoban = v.npoban.trim();
  if (v.want_paper) out.want_paper = true;
  if (v.buyer_name.trim()) out.buyer_name = v.buyer_name.trim();
  if (v.buyer_address.trim()) out.buyer_address = v.buyer_address.trim();
  return out;
}

const GROUP = /\B(?=(\d{3})+(?!\d))/g;
/** 整數元加千分位（例如 1,050）。 */
export function yuan(n: number): string {
  const s = Math.abs(Math.trunc(n)).toString().replace(GROUP, ",");
  return n < 0 ? `-${s}` : s;
}

/** 張數、號碼數之類的整數加千分位（與 `yuan` 同一種寫法，只是不是金額）。 */
export const count = yuan;

/** 金額欄位（整數元，0 以上）；不是整數時回 null。 */
export function wholeYuan(text: string): number | null {
  const t = text.trim().replace(/,/g, "");
  return /^\d+$/.test(t) ? Number(t) : null;
}

/** 期別（雙月）：民國年加雙月的第二個月，例如 115 年 11–12 月是 `11512`。 */
export const PERIOD_RE = /^(\d{3})(0[2468]|1[02])$/;

export function periodLabel(code: string): string {
  const m = PERIOD_RE.exec(code);
  if (!m) return code;
  const end = Number(m[2]);
  return `${Number(m[1])}年${end - 1}-${end}月`;
}

/** 從某一期往前（`step = -1`）或往後（`step = 1`）數 `count` 期（含這一期），以臺灣日期計算本期。 */
export function periodsFrom(now: Date, count: number, step: 1 | -1): string[] {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "numeric" }).formatToParts(now);
  let year = Number(parts.find((p) => p.type === "year")?.value) - 1911;
  let month = Number(parts.find((p) => p.type === "month")?.value);
  if (month % 2) month += 1;
  const out: string[] = [];
  for (let i = 0; i < count; i++) {
    out.push(`${year}${String(month).padStart(2, "0")}`);
    month += 2 * step;
    if (month < 1) {
      month += 12;
      year -= 1;
    } else if (month > 12) {
      month -= 12;
      year += 1;
    }
  }
  return out;
}

function taipeiFormat(iso: string | null | undefined, withTime: boolean): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const time = withTime ? ({ hour: "2-digit", minute: "2-digit", hour12: false } as const) : {};
  return new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit", ...time }).format(d);
}

/** 時間的白話（臺灣時間，到分鐘，例如 `2026-11-06 10:00`）；電子發票各頁共用這一種寫法。 */
export function taipeiTime(iso: string | null | undefined): string {
  return taipeiFormat(iso, true);
}

/** 臺灣日期（例如 `2026-11-06`），與 `taipeiTime` 同一種寫法、只到日。 */
export function taipeiDate(iso: string | null | undefined): string {
  return taipeiFormat(iso, false);
}

/** 寫入回應的提醒（`warnings[].label`，後端的白話）；沒有時是空陣列。 */
export function mutationWarnings(res: unknown): string[] {
  const list = (res as { warnings?: unknown } | null)?.warnings;
  if (!Array.isArray(list)) return [];
  return list.map((w) => (w && typeof w === "object" ? (w as { label?: unknown }).label : null)).filter((l): l is string => typeof l === "string" && l.trim() !== "");
}
