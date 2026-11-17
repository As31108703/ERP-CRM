import { decodeError, get, notify, plainGetInit } from "../../../../api/client";
import type { AgingOut, BalancesView, CheckOut, ExpenseCategory, OpenItemOut, PartyBalance, StatementOut } from "../../../../api/types";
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
  balancesViews: `${BASE}/balances/views`,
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

/** 手動改勾選後，等使用者停下來再問後端多出多少（毫秒）。 */
export const LABEL_DEBOUNCE_MS = 250;

/** 自動勾選的建議與多收（多付）說明（`GET /open-items/suggest`）。 */
export interface SuggestOut {
  items: { open_item_id: string; amount: number }[];
  /** 後端算出這次可以抵的金額（匯費算不算由後端決定）。 */
  usable: number;
  /** 多出來的錢怎麼處理的說明（後端組好）；沒有多出來或沒有對象時是 null。 */
  excess_label: string | null;
}

/**
 * `amount`、`fee`、`method` 分開送，由後端決定匯費算不算。`allocated` 有值時是使用者目前勾選的合計，
 * 後端依它組 `excess_label`（`items` 仍是建議，畫面不拿來改勾選）。
 */
export async function fetchSuggest(side: "receivable" | "payable", party: PartyRef, amount: number, fee: number, allocated: number | null = null, method: string | null = null): Promise<SuggestOut> {
  const url = `${MONEY_API.suggest}?${qs({ side, ...partyParams(party), amount, fee, allocated, method: method || null })}`;
  const res = await get<Partial<SuggestOut>>(url);
  return { items: res.items ?? [], usable: res.usable ?? 0, excess_label: res.excess_label ?? null };
}

/** 費用類別；最近用過的排在最前面（後端已排好，這裡只確保 `recent` 的在前，順序不變）。 */
export async function fetchCategories(): Promise<ExpenseCategory[]> {
  const list = itemsOf(await get<ExpenseCategory[] | { items: ExpenseCategory[] }>(MONEY_API.categories));
  return [...list.filter((c) => c.recent), ...list.filter((c) => !c.recent)];
}

/** 欠款頁可以看的頁籤（後端依權限給）。 */
export async function fetchBalancesViews(): Promise<BalancesView[]> {
  return get<BalancesView[]>(MONEY_API.balancesViews);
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
/**
 * 發票種類的選項：`tax_included_label` 不是 null 的種類可以勾「金額含稅」（勾選框的文字就是它），
 * `tax_included_default` 是選這個種類時的預設勾選（後端定義，Ruling T19-m4）。
 */
export interface InvoiceFormatOption extends AccOption {
  tax_included_label?: string | null;
  tax_included_default?: boolean;
}

export interface MoneyOptions {
  /** 收款、付款的方式（匯款、現金、支票）。 */
  money_methods: AccOption[];
  /** 統一發票的種類（白話選項）。 */
  invoice_formats: InvoiceFormatOption[];
  /** 費用發票能不能扣抵（後端給的值與白話名稱，第一個是預設）。 */
  deduction_codes: AccOption[];
  /** 支票狀態（篩選用）。 */
  check_statuses: AccOption[];
}

export async function fetchMoneyOptions(): Promise<MoneyOptions> {
  const res = await get<Partial<MoneyOptions>>(ACC_API.options);
  return { money_methods: res.money_methods ?? [], invoice_formats: res.invoice_formats ?? [], deduction_codes: res.deduction_codes ?? [], check_statuses: res.check_statuses ?? [] };
}

/**
 * 打開附件（`GET /attachments/{id}`，帶公司標頭）：在新分頁顯示照片或 PDF，回傳 null。
 * 瀏覽器擋住新分頁時不離開目前的頁面（草稿還沒存的內容會不見），改回傳附件的 blob 網址，
 * 由畫面顯示「按這裡打開」的連結；這份網址由呼叫的畫面負責釋放（`URL.revokeObjectURL`）。
 */
export async function openAttachment(id: string): Promise<string | null> {
  const win = window.open("", "_blank");
  const res = await fetch(`${MONEY_API.attachments}/${encodeURIComponent(id)}`, plainGetInit());
  if (!res.ok) {
    win?.close();
    throw notify(await decodeError(res));
  }
  const url = URL.createObjectURL(await res.blob());
  if (!win) return url;
  win.location.href = url;
  // 新分頁載入後就不需要這份 blob 網址
  setTimeout(() => URL.revokeObjectURL(url), ATTACHMENT_URL_TTL_MS);
  return null;
}

/** 附件的 blob 網址保留多久（毫秒）才釋放。 */
export const ATTACHMENT_URL_TTL_MS = 60_000;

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
  allocTitle: string;
  testid: string;
}

