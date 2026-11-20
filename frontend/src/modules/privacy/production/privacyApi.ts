import { get, mutateTransient } from "../../../api/client";
import type { MutationResult, PrivacyLookup, PrivacyOptions, PrivacyRequestsView } from "../../../api/types";

/**
 * 個資請求的路徑（子專案 6 Task 20 的 HTTP）。查找鍵（email、手機…）只放在 POST 的 body，不進網址；
 * 含查找鍵的寫入一律用 `mutateTransient`（不存成 pending，sessionStorage 不留下當事人資料）。
 */
export const PRIVACY_API = {
  options: "/api/v1/privacy/options",
  requests: "/api/v1/privacy/requests",
  close: (id: number) => `/api/v1/privacy/requests/${encodeURIComponent(String(id))}/close`,
  lookup: "/api/v1/privacy/lookup",
  export: "/api/v1/privacy/export",
  exportDownload: (token: string) => `/api/v1/privacy/exports/${encodeURIComponent(token)}`,
  erase: "/api/v1/privacy/erase",
  reveal: "/api/v1/privacy/reveal",
};

/** 當事人資料檔的下載檔名。 */
export const SUBJECT_EXPORT_FILENAME = "當事人資料.xlsx";

/** 查找鍵（種類與輸入的值）；只放在元件的區域狀態。 */
export interface SubjectKey {
  key_kind: string;
  key_value: string;
}

export function fetchPrivacyOptions(): Promise<PrivacyOptions> {
  return get<PrivacyOptions>(PRIVACY_API.options);
}

export function fetchPrivacyRequests(): Promise<PrivacyRequestsView> {
  return get<PrivacyRequestsView>(PRIVACY_API.requests);
}

export function lookupSubject(key: SubjectKey): Promise<PrivacyLookup> {
  return mutateTransient<PrivacyLookup>("POST", PRIVACY_API.lookup, { key_kind: key.key_kind, key_value: key.key_value });
}

export function privacyWrite(path: string, body: Record<string, unknown>): Promise<MutationResult> {
  return mutateTransient<MutationResult>("POST", path, body);
}

/** 期限的白話說明：逾期為負數。 */
export function dueText(daysLeft: number): string {
  if (daysLeft < 0) return `已逾期 ${-daysLeft} 天`;
  if (daysLeft === 0) return "今天到期";
  return `還有 ${daysLeft} 天`;
}

/** 後端輸出的這個欄位是遮罩值（`pii_masked` 列出的欄位；看得到完整值的人沒有這個鍵）。 */
export function isMasked(row: object | null | undefined, column: string): boolean {
  const masked = (row as { pii_masked?: unknown } | null | undefined)?.pii_masked;
  return Array.isArray(masked) && masked.includes(column);
}
