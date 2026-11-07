import { get } from "../../../api/client";

/** 存貨明細帳（後端 `GET /api/v1/inventory/ledger`）。金額欄位只有 cost:read 的角色、且是已結算月份才有。 */
export interface LedgerRow {
  date: string;
  doc_kind?: string | null;
  doc_id?: string | null;
  doc_no: string | null;
  summary: string;
  in_qty: string | null;
  out_qty: string | null;
  balance_qty: string;
  /** 分；沒有成本權限或月份未結算時不存在。 */
  amount_minor?: number | null;
}

export interface LedgerOpening { item_id: string; item_code?: string | null; item_name?: string | null; opening_qty: string }

export interface LedgerData {
  rows: LedgerRow[];
  /** 只查一項商品時才有；依商品種類查詢時為 null，改看 `openings`（每項商品各自的期初）。 */
  opening_qty?: string | null;
  openings?: LedgerOpening[];
  item?: { code?: string | null; name?: string | null } | null;
}

export interface LedgerQuery {
  item_id?: string;
  warehouse_id?: string;
  item_type?: string;
  from?: string;
  to?: string;
}

/** 報表查詢字串（存貨明細帳、在製品明細帳、生產日報表共用）：空值不放進去，`format` 放最後。 */
export function ledgerQuery(q: object, format?: "json" | "xlsx"): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(q)) if (typeof v === "string" && v) p.set(k, v);
  if (format) p.set("format", format);
  return p.toString();
}

export async function fetchLedger(q: LedgerQuery): Promise<LedgerData> {
  const res = await get<{ rows?: LedgerRow[]; items?: LedgerRow[]; opening_qty?: string | null; openings?: LedgerOpening[]; item?: LedgerData["item"] }>(`/api/v1/inventory/ledger?${ledgerQuery(q, "json")}`);
  return { rows: res.rows ?? res.items ?? [], opening_qty: res.opening_qty ?? null, openings: res.openings ?? [], item: res.item ?? null };
}

/** 期初結存列：單一商品用 `opening_qty`；依種類查詢時每項商品一列（不同商品的數量不能相加）。 */
export function openingRows(d: LedgerData): { key: string; label: string; qty: string }[] {
  if (d.opening_qty !== null && d.opening_qty !== undefined) return d.opening_qty ? [{ key: "single", label: "期初結存", qty: d.opening_qty }] : [];
  return (d.openings ?? []).map((o) => ({ key: o.item_id, label: `期初結存　${[o.item_code, o.item_name].filter(Boolean).join(" ")}`, qty: o.opening_qty }));
}

