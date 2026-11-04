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

export interface LedgerData {
  rows: LedgerRow[];
  opening_qty?: string | null;
  item?: { code?: string | null; name?: string | null } | null;
}

export interface LedgerQuery {
  item_id?: string;
  warehouse_id?: string;
  item_type?: string;
  from?: string;
  to?: string;
}

export function ledgerQuery(q: LedgerQuery, format?: "json" | "xlsx"): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(q)) if (v) p.set(k, v);
  if (format) p.set("format", format);
  return p.toString();
}

export async function fetchLedger(q: LedgerQuery): Promise<LedgerData> {
  const res = await get<{ rows?: LedgerRow[]; items?: LedgerRow[]; opening_qty?: string | null; item?: LedgerData["item"] }>(`/api/v1/inventory/ledger?${ledgerQuery(q, "json")}`);
  return { rows: res.rows ?? res.items ?? [], opening_qty: res.opening_qty ?? null, item: res.item ?? null };
}

export const ITEM_TYPE_OPTIONS = [
  { value: "", label: "全部商品" },
  { value: "goods", label: "一般商品" },
  { value: "material", label: "原物料" },
  { value: "semi", label: "半成品" },
  { value: "finished", label: "製成品" },
];
