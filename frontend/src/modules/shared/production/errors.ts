import { ApiError } from "../../../api/client";
import { authErrorMessage } from "../../../lib/authErrors";

/** 進銷存錯誤的白話說明：沒有特別說明的一律顯示後端的 `message`（後端已是白話）。 */
export function erpErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    switch (err.code) {
      case "tax_id_invalid":
        return "統一編號要是 8 位數字，請對照登記資料再核對一次。";
    }
  }
  return authErrorMessage(err);
}
