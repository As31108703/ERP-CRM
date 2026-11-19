import { ApiError } from "../../../api/client";
import { waitSeconds } from "../../../lib/authErrors";

/** 後端沒有給訊息時的通用說明（不依錯誤碼另寫訊息）。 */
export const GENERIC_ERROR = "沒有成功，請稍後再試；一直失敗的話請聯絡系統管理員。";
/** 不是後端回應的錯誤（程式例外）。 */
export const UNEXPECTED_ERROR = "發生未預期的錯誤，請再試一次。";

/**
 * 進銷存錯誤的說明：後端的 `message` 已是白話，一律照登原文，前端不另寫訊息對照表。
 * 後端沒有訊息時只用一句通用說明（不依錯誤碼查表）。回應帶建議等待時間（`retry_after_ms`）時，
 * 在後面補「（約 N 秒後再試）」；訊息本身已經寫了同樣的秒數就不重複補。
 */
export function erpErrorMessage(err: unknown): string {
  if (!(err instanceof ApiError)) return UNEXPECTED_ERROR;
  const text = err.message.trim() || GENERIC_ERROR;
  const seconds = waitSeconds(err);
  if (seconds === null || text.includes(`${seconds} 秒`)) return text;
  return `${text}（約 ${seconds} 秒後再試）`;
}

/**
 * 命令被後端拒絕（4xx，例如另一個分頁已經改了狀態而回 409）：畫面上的清單可能已經過期，呼叫端應該
 * 重新讀取一次並保留錯誤訊息。網路錯誤、429 與 5xx 不算（狀態沒有變，重讀也一樣）。
 */
export function staleAfter(err: unknown): boolean {
  return err instanceof ApiError && err.status >= 400 && err.status < 500 && err.status !== 429;
}
