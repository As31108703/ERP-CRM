import { ApiError } from "../../../api/client";
import { authErrorMessage } from "../../../lib/authErrors";

/**
 * 進銷存錯誤的說明：後端的 `message` 已是白話，一律照登原文，前端不另寫訊息對照表
 * （包括 `tax_id_invalid`、`bank_account_*`）。沒有訊息或不是後端錯誤時才用共用的通用說明。
 */
export function erpErrorMessage(err: unknown): string {
  if (err instanceof ApiError && err.message.trim()) return err.message;
  return authErrorMessage(err);
}
