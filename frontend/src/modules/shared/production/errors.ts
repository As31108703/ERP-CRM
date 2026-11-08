import { ApiError } from "../../../api/client";
import { authErrorMessage, waitSeconds } from "../../../lib/authErrors";

/**
 * 進銷存錯誤的說明：後端的 `message` 已是白話，一律照登原文，前端不另寫訊息對照表
 * （包括 `tax_id_invalid`、`bank_account_*`）。回應帶建議等待時間（`retry_after_ms`）時，
 * 不論錯誤碼都在後面補「（約 N 秒後再試）」。沒有訊息或不是後端錯誤時才用共用的通用說明。
 */
export function erpErrorMessage(err: unknown): string {
  if (err instanceof ApiError && err.message.trim()) {
    const seconds = waitSeconds(err);
    return seconds === null ? err.message : `${err.message}（約 ${seconds} 秒後再試）`;
  }
  return authErrorMessage(err);
}
