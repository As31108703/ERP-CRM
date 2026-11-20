import { safeSession } from "./storage";

/**
 * 平台支援人員的檢視（支援模式，細部設計 §5.5.7、preflight R-27）。
 *
 * 平台後台「進入」一個支援授權時，會開啟主網站 `/?support_token=…`（一次性、60 秒）。
 * - `main.ts` 在建立 app 與路由、送出任何請求之前呼叫 `captureSupportToken`：把權杖取出放在記憶體，
 *   立刻以 `history.replaceState` 從網址移除（不留在網址列、瀏覽紀錄與 Referer），網址改成
 *   `/#/support`，由那一頁請使用者確認後才兌換（review M-7）。
 * - 兌換成功（`POST /api/v1/support/session/start`）後，把授權編號與公司存在這個分頁的
 *   sessionStorage（不是權杖；身分在 HttpOnly cookie `erpcrm_support`），重新整理仍是支援模式。
 */

export const SUPPORT_PARAM = "support_token";
export const SUPPORT_ROUTE = "support-session";
const STORAGE_KEY = "erpcrm.support.v1";
const TOKEN_PATTERN = /^[A-Za-z0-9_-]{16,256}$/;

let heldToken: string | null = null;

/**
 * 從網址取出支援入口權杖並清掉網址中的權杖。網址沒有 `support_token` 時不做任何事，回傳 false。
 * 有的話（格式不對也一樣）一律換成 `/#/support`，由那一頁說明。
 */
export function captureSupportToken(loc: Location = window.location, hist: History = window.history): boolean {
  const params = new URLSearchParams(loc.search);
  if (!params.has(SUPPORT_PARAM)) return false;
  const token = params.get(SUPPORT_PARAM) ?? "";
  heldToken = TOKEN_PATTERN.test(token) ? token : null;
  params.delete(SUPPORT_PARAM);
  const rest = params.toString();
  hist.replaceState(null, "", `${loc.pathname}${rest ? `?${rest}` : ""}#/support`);
  return true;
}

/** 等待確認的入口權杖（沒有時為 null）。 */
export function peekSupportToken(): string | null {
  return heldToken;
}

/** 權杖已兌換、確定失效或使用者取消時清除。 */
export function clearSupportToken(): void {
  heldToken = null;
}

/** 測試用：直接放入權杖。 */
export function holdSupportToken(token: string | null): void {
  heldToken = token;
}

export interface SavedSupport {
  grant_id: string;
  company_id: string;
}

/** 這個分頁目前的支援工作階段（授權編號與公司）；沒有時為 null。 */
export function readSupport(): SavedSupport | null {
  const raw = safeSession.get(STORAGE_KEY);
  if (!raw) return null;
  try {
    const data = JSON.parse(raw) as Partial<SavedSupport>;
    if (typeof data.grant_id === "string" && data.grant_id && typeof data.company_id === "string" && data.company_id) {
      return { grant_id: data.grant_id, company_id: data.company_id };
    }
  } catch {
    // 內容損壞：當成沒有
  }
  safeSession.remove(STORAGE_KEY);
  return null;
}

export function saveSupport(saved: SavedSupport): void {
  safeSession.set(STORAGE_KEY, JSON.stringify(saved));
}

export function clearSupport(): void {
  safeSession.remove(STORAGE_KEY);
}
