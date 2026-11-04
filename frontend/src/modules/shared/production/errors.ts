import { ApiError } from "../../../api/client";
import { authErrorMessage } from "../../../lib/authErrors";

/** 進銷存錯誤的白話說明：沒有特別說明的一律顯示後端的 `message`（後端已是白話）。 */
export function erpErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    switch (err.code) {
      case "tax_id_invalid":
        return "統一編號要是 8 位數字，請對照登記資料再核對一次。";
      case "bank_account_taken":
        return "這個銀行帳號已經登記在另一家供應商，請確認是不是重複建立。";
    }
  }
  return authErrorMessage(err);
}
