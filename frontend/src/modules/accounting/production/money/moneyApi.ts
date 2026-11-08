import { decodeError, get, notify, plainGetInit } from "../../../../api/client";
import type { AgingOut, CheckOut, ExpenseCategory, OpenItemOut, PartyBalance, StatementOut } from "../../../../api/types";
import { type AccOption, ACC_API } from "../components/accountingApi";

/** 收款、付款、費用、欠款、支票的 API 路徑（Task 9、10 的 HTTP 契約）。寫入一律經 `store.run`。 */
const BASE = "/api/v1/accounting";
export const MONEY_API = {
  receipts: `${BASE}/receipts`,
  payments: `${BASE}/payments`,
  expenses: `${BASE}/expenses`,
  openItems: `${BASE}/open-items`,
  suggest: `${BASE}/open-items/suggest`,
  categories: `${BASE}/expense-categories`,
  attachments: `${BASE}/attachments`,
  checks: `${BASE}/checks`,
  check: (id: string, verb: string) => `${BASE}/checks/${encodeURIComponent(id)}/${encodeURIComponent(verb)}`,
  partyBalance: `${BASE}/party-balance`,
  aging: (side: "ar" | "ap") => `${BASE}/${side}/aging`,
  statement: (side: "ar" | "ap") => `${BASE}/${side}/statement`,
} as const;

function qs(params: Record<string, string | number | null | undefined>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") p.set(k, String(v));
  return p.toString();
}

/** 後端可能回陣列或 `{items}`，兩種都接受。 */
function itemsOf<T>(res: T[] | { items?: T[] }): T[] {
  return Array.isArray(res) ? res : (res.items ?? []);
}

/** 往來對象：`kind` 為 `none` 時是「其他」（沒有指定對象的應付）。 */
export interface PartyRef {
  kind: string;
  id: string | null;
}

function partyParams(party: PartyRef): Record<string, string | null> {
  return party.kind === "none" ? { party_kind: "none" } : { party_kind: party.kind, party_id: party.id };
}

export async function fetchOpenItems(side: "receivable" | "payable", party: PartyRef): Promise<OpenItemOut[]> {
  return itemsOf(await get<OpenItemOut[] | { items: OpenItemOut[] }>(`${MONEY_API.openItems}?${qs({ side, ...partyParams(party), status: "open" })}`));
}

export async function fetchSuggest(side: "receivable" | "payable", party: PartyRef, amount: number): Promise<{ open_item_id: string; amount: number }[]> {
  const url = `${MONEY_API.suggest}?${qs({ side, ...partyParams(party), amount })}`;
  return itemsOf(await get<{ open_item_id: string; amount: number }[] | { items: { open_item_id: string; amount: number }[] }>(url));
}

/** 費用類別；最近用過的排在最前面（後端已排好，這裡只確保 `recent` 的在前，順序不變）。 */
export async function fetchCategories(): Promise<ExpenseCategory[]> {
  const list = itemsOf(await get<ExpenseCategory[] | { items: ExpenseCategory[] }>(MONEY_API.categories));
  return [...list.filter((c) => c.recent), ...list.filter((c) => !c.recent)];
}

export function fetchAging(side: "ar" | "ap", asOf: string): Promise<AgingOut> {
  return get(`${MONEY_API.aging(side)}?${qs({ as_of: asOf, group: "party" })}`);
}

export function fetchStatement(side: "ar" | "ap", partyKind: string, partyId: string): Promise<StatementOut> {
  return get(`${MONEY_API.statement(side)}?${qs({ party_kind: partyKind, party_id: partyId })}`);
}

export async function fetchChecks(status: string): Promise<CheckOut[]> {
  return itemsOf(await get<CheckOut[] | { items: CheckOut[] }>(status ? `${MONEY_API.checks}?${qs({ status })}` : MONEY_API.checks));
}

export function fetchPartyBalance(partyKind: string, partyId: string): Promise<PartyBalance> {
  return get(`${MONEY_API.partyBalance}?${qs({ party_kind: partyKind, party_id: partyId })}`);
}

/** 收付款與費用頁用到的選項（名稱是後端定義，前端不另存）。 */
export interface MoneyOptions {
  /** 收款、付款的方式（匯款、現金、支票）。 */
  money_methods: AccOption[];
  /** 統一發票的種類（白話選項）。 */
  invoice_formats: AccOption[];
  /** 支票狀態（篩選用）。 */
  check_statuses: AccOption[];
}

export async function fetchMoneyOptions(): Promise<MoneyOptions> {
  const res = await get<Partial<MoneyOptions>>(ACC_API.options);
  return { money_methods: res.money_methods ?? [], invoice_formats: res.invoice_formats ?? [], check_statuses: res.check_statuses ?? [] };
}

/** 打開附件（`GET /attachments/{id}`，帶公司標頭）：在新分頁顯示照片或 PDF。 */
export async function openAttachment(id: string): Promise<void> {
  const win = window.open("", "_blank");
  const res = await fetch(`${MONEY_API.attachments}/${encodeURIComponent(id)}`, plainGetInit());
  if (!res.ok) {
    win?.close();
    throw notify(await decodeError(res));
  }
  const url = URL.createObjectURL(await res.blob());
  if (win) win.location.href = url;
  else window.location.assign(url);
}

/** 檔案 → base64（不含 `data:` 前綴）。 */
export function fileToBase64(file: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error ?? new Error("讀不到這個檔案"));
    reader.onload = () => {
      const s = String(reader.result ?? "");
      const comma = s.indexOf(",");
      resolve(comma >= 0 ? s.slice(comma + 1) : s);
    };
    reader.readAsDataURL(file);
  });
}

/** 收款單與付款單共用的畫面設定（收款頁、付款頁各自給一份）。 */
export interface CashDocConfig {
  base: string;
  kind: string;
  path: string;
  code: string;
  title: string;
  lead: string;
  side: "receivable" | "payable";
  /** 往來對象的選擇：收款只有客戶；付款是供應商或「其他」（`none`，沒有指定對象）。 */
  partyKinds: { value: "customer" | "supplier" | "none"; label: string }[];
  partyLabel: string;
  amountLabel: string;
  feeLabel: string;
  /** 匯費算不算在這次可以抵的金額裡（收款：對方少匯的匯費算；付款：我們自己付的匯費不算）。 */
  feeCounts: boolean;
  allocTitle: string;
  /** 勾選合計小於金額時的說明。 */
  excessText: (n: string) => string;
  testid: string;
}

