import { get, preference } from "../../../api/client";
import type { EinvAttention, EinvDetail, EinvListPage, EinvResponsibility, EinvStatusView, EinvVerify } from "../../../api/types";
import { downloadFile } from "../../../lib/download";

/**
 * 電子發票的 HTTP 路徑（SP4 Task 3、5、7、9、13 的契約）。讀取用 `get`；寫入（命令）一律經
 * `store.run`，帶發票或折讓 id 的命令要送 `If-Match-Record`（`row_version`）。
 */
const BASE = "/api/v1/einvoice";
const seg = (id: string) => encodeURIComponent(id);
export const EINV_API = {
  invoices: `${BASE}/invoices`,
  invoice: (id: string) => `${BASE}/invoices/${seg(id)}`,
  invoiceVerb: (id: string, verb: string) => `${BASE}/invoices/${seg(id)}/${verb}`,
  allowanceVerb: (id: string, verb: string) => `${BASE}/allowances/${seg(id)}/${verb}`,
  proofPdf: (id: string) => `${BASE}/invoices/${seg(id)}/proof.pdf`,
  attention: `${BASE}/attention`,
  bySource: `${BASE}/by-source`,
  responsibility: `${BASE}/responsibility`,
  verify: `${BASE}/verify`,
} as const;

/** 電子發票設定精靈（SP4 Task 14 的頁面）。 */
export const SETUP_PATH = "/erp/einvoice/setup";
export const INVOICES_PATH = "/erp/einvoice/invoices";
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
  q?: string;
  cursor?: string | null;
}

export function fetchInvoices(query: InvoiceQuery): Promise<EinvListPage> {
  return get(`${EINV_API.invoices}${qs({ period: query.period, q: query.q?.trim(), cursor: query.cursor ?? undefined })}`);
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

export function fetchResponsibility(channelAccountId: string, at?: string | null): Promise<EinvResponsibility> {
  return get(`${EINV_API.responsibility}${qs({ channel_account_id: channelAccountId, at })}`);
}

/** 驗證手機條碼或捐贈碼：不是命令，不存未確認的操作（只帶 csrf 與公司）。 */
export function verifyCode(kind: "mobile_barcode" | "love_code", code: string): Promise<EinvVerify> {
  return preference("POST", EINV_API.verify, { kind, code });
}

/** 下載 B2B 證明聯；回傳 null 表示成功，否則是後端的錯誤訊息。 */
export function downloadProof(id: string, number: string | null): Promise<string | null> {
  return downloadFile(EINV_API.proofPdf(id), `${number ?? "發票"}-證明聯.pdf`);
}

/**
 * 全額折讓的明細（作廢改開全額折讓單時用）：還沒有任何折讓時，照發票明細逐列折讓（數量 1、單價＝該列金額，
 * 金額口徑與發票相同：B2C 含稅、B2B 未稅）；已有折讓、只剩一個稅別的 B2C 發票，折讓剩下的含稅金額。
 * 其他情況（已有折讓的 B2B 或混合稅別）沒辦法在前端拆出各列的剩餘金額，回 null，由使用者自己填折讓明細。
 */
export function fullAllowanceLines(inv: EinvDetail): { description: string; qty: string; unit_price_minor: number; tax_type: string }[] | null {
  const remaining = inv.actions.allowance.remaining;
  if (remaining <= 0 || !inv.lines.length) return null;
  if (inv.allowance_total === 0) {
    return inv.lines.filter((l) => l.amount > 0).map((l) => ({ description: l.description, qty: "1", unit_price_minor: l.amount * 100, tax_type: l.tax_type }));
  }
  const types = new Set(inv.lines.map((l) => l.tax_type));
  if (inv.kind !== "b2c" || types.size !== 1) return null;
  return [{ description: inv.lines[0].description, qty: "1", unit_price_minor: remaining * 100, tax_type: inv.lines[0].tax_type }];
}


/**
 * 消費者選項（手機條碼、捐贈碼、紙本）。格式檢查與後端 `request_mapping` 相同，輸入時就能告訴使用者，
 * 格式對了才問加值中心（`verifyCode`）。手機條碼欄位送出時的載具類別是後端的手機條碼代碼。
 */
export const MOBILE_BARCODE_RE = /^\/[0-9A-Z.+-]{7}$/;
export const LOVE_CODE_RE = /^\d{3,7}$/;
export const MSG_MOBILE_FORMAT = "手機條碼是 8 碼、以 / 開頭";
export const MSG_LOVE_FORMAT = "捐贈碼是 3 到 7 位數字";
const MOBILE_BARCODE_TYPE = "3J0002";

export interface ConsumerValues {
  carrier_id: string;
  npoban: string;
  want_paper: boolean;
  buyer_name: string;
  buyer_address: string;
}

export function emptyConsumer(): ConsumerValues {
  return { carrier_id: "", npoban: "", want_paper: false, buyer_name: "", buyer_address: "" };
}

/** 消費者選項的格式問題（送出前擋下）；沒有問題回 null。 */
export function consumerProblem(v: ConsumerValues): string | null {
  const barcode = v.carrier_id.trim();
  const love = v.npoban.trim();
  if (barcode && !MOBILE_BARCODE_RE.test(barcode)) return MSG_MOBILE_FORMAT;
  if (love && !LOVE_CODE_RE.test(love)) return MSG_LOVE_FORMAT;
  if (barcode && love) return "手機條碼與捐贈碼只能擇一";
  return null;
}

/** 消費者選項 → 開立或更正的欄位（只放有填的）。 */
export function consumerBody(v: ConsumerValues): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  const barcode = v.carrier_id.trim();
  if (barcode) {
    out.carrier_type = MOBILE_BARCODE_TYPE;
    out.carrier_id = barcode;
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
