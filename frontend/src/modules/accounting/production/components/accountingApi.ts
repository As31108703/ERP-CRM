import { ApiError, get } from "../../../../api/client";
import type { AccountOut, AccSettingsOut, BankAccountOut, StandardAccountOut } from "../../../../api/types";

/** 會計模組的 API 路徑（Task 1、2 的 HTTP 契約）。寫入一律經 `store.run`（命令管線、`If-Match-Record`）。 */
export const ACC_API = {
  settings: "/api/v1/accounting/settings",
  accounts: "/api/v1/accounting/accounts",
  standard: "/api/v1/accounting/accounts/standard",
  account: (id: string) => `/api/v1/accounting/accounts/${encodeURIComponent(id)}`,
  archiveAccount: (id: string) => `/api/v1/accounting/accounts/${encodeURIComponent(id)}/archive`,
  moveRole: (role: string) => `/api/v1/accounting/accounts/roles/${encodeURIComponent(role)}/move`,
  roleTargets: (role: string) => `/api/v1/accounting/accounts/role-targets?role=${encodeURIComponent(role)}`,
  bankAccounts: "/api/v1/accounting/bank-accounts",
  bankAccount: (id: string) => `/api/v1/accounting/bank-accounts/${encodeURIComponent(id)}`,
  archiveBankAccount: (id: string) => `/api/v1/accounting/bank-accounts/${encodeURIComponent(id)}/archive`,
  options: "/api/v1/erp/options",
} as const;

export function fetchAccounts(includeArchived = false): Promise<{ items: AccountOut[] }> {
  return get(includeArchived ? `${ACC_API.accounts}?include_archived=true` : ACC_API.accounts);
}

export function fetchStandardAccounts(q: string): Promise<{ items: StandardAccountOut[] }> {
  const text = q.trim();
  return get(text ? `${ACC_API.standard}?q=${encodeURIComponent(text)}` : ACC_API.standard);
}

/** 某個系統角色可以移過去的科目，由後端依規則算好；前端照列，不另外過濾。 */
export interface RoleTarget {
  id: string;
  code: string;
  name: string;
}

export async function fetchRoleTargets(role: string): Promise<RoleTarget[]> {
  const res = await get<RoleTarget[] | { items: RoleTarget[] }>(ACC_API.roleTargets(role));
  return Array.isArray(res) ? res : (res.items ?? []);
}

export function fetchBankAccounts(includeArchived = false): Promise<{ items: BankAccountOut[] }> {
  return get(includeArchived ? `${ACC_API.bankAccounts}?include_archived=true` : ACC_API.bankAccounts);
}

export function fetchSettings(): Promise<AccSettingsOut> {
  return get(ACC_API.settings);
}

/** 後端 `/erp/options` 中會計用到的選項（名稱是後端定義，前端不另存）。 */
export interface AccOption {
  value: string;
  label: string;
}
/** 系統角色（後端 `coa/roles.py` 的 `ROLES`）：值是角色鍵，名稱是白話名稱。 */
export type AccRoleOption = AccOption;
export interface AccOptions {
  account_roles: AccRoleOption[];
  vat_cycles: AccOption[];
  /** 營業稅申報書的縣市別代號（法規列舉）與自行或委任申報（Task 19）。 */
  vat_counties: AccOption[];
  vat_filer_modes: AccOption[];
  /** 傳票狀態（草稿、已過帳、已作廢等），給傳票清單篩選用（Task 8 加入）。 */
  voucher_statuses: AccOption[];
  /** 科目的正常餘額方向（後端 `roles.NORMAL_SIDE_LABELS`）。 */
  normal_sides: AccOption[];
}

export async function fetchAccOptions(): Promise<AccOptions> {
  const res = await get<Partial<AccOptions>>(ACC_API.options);
  return {
    account_roles: res.account_roles ?? [],
    vat_cycles: res.vat_cycles ?? [],
    vat_counties: res.vat_counties ?? [],
    vat_filer_modes: res.vat_filer_modes ?? [],
    voucher_statuses: res.voucher_statuses ?? [],
    normal_sides: res.normal_sides ?? [],
  };
}

/** 科目顯示為「代碼 名稱」。 */
export function accountText(a: Pick<AccountOut, "code" | "name">): string {
  return `${a.code} ${a.name}`;
}

/** 依 NFKC + 小寫比對代碼或名稱（零維護的機械正規化）。 */
export function normalizeQuery(s: string): string {
  return s.normalize("NFKC").toLowerCase().trim();
}

export function matchesAccount(a: Pick<AccountOut, "code" | "name">, q: string): boolean {
  const needle = normalizeQuery(q);
  if (!needle) return true;
  return normalizeQuery(a.code).includes(needle) || normalizeQuery(a.name).includes(needle);
}

/**
 * 給 `PlainError` 的錯誤：後端錯誤原樣傳下去；其他（例如連不上）包成只有一句話的錯誤。
 * `fallback` 是沒有任何訊息時的說明。
 */
export function asApiError(err: unknown, fallback: string): ApiError | null {
  if (err instanceof ApiError) return err;
  if (err === null || err === undefined) return fallback ? new ApiError(0, "client_error", fallback) : null;
  const msg = err instanceof Error && err.message ? err.message : fallback;
  return new ApiError(0, "client_error", msg);
}
