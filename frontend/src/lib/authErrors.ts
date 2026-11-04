import { ApiError } from "../api/client";

/** 密碼至少幾個字元（以字元計），與後端 `passwords.MIN_LENGTH` 相同；送出前先提示，最後仍以後端為準。 */
export const PASSWORD_MIN = 12;

/** 密碼長度是否足夠（以 Unicode 字元計，與後端相同）。 */
export function passwordLongEnough(value: string): boolean {
  return [...value].length >= PASSWORD_MIN;
}

/** 429 回應建議等待的秒數（至少 1 秒）；沒有時回傳 null。 */
export function waitSeconds(err: unknown): number | null {
  if (!(err instanceof ApiError) || err.retryAfterMs === null) return null;
  return Math.max(1, Math.ceil(err.retryAfterMs / 1000));
}

/**
 * 正式模式帳號與公司相關錯誤的白話說明（原因＋下一步）。沒有特別說明的錯誤沿用後端訊息。
 * `reauth`：改密碼、設定兩步驟驗證等需要再次輸入密碼的操作，`login_failed` 代表目前的密碼打錯。
 */
export function authErrorMessage(err: unknown, context: "login" | "reauth" | "general" = "general"): string {
  if (!(err instanceof ApiError)) return "發生未預期的錯誤，請再試一次。";
  const seconds = waitSeconds(err);
  switch (err.code) {
    case "login_throttled":
      return seconds ? `嘗試次數太多，請等 ${seconds} 秒後再試。` : "嘗試次數太多，請稍等一下再試。";
    case "rate_limit":
    case "rate_limited":
      return seconds ? `操作太頻繁，請等 ${seconds} 秒後再試。` : "操作太頻繁，請稍等一下再試。";
    case "login_failed":
      return context === "reauth"
        ? "目前的密碼不正確。連續輸錯 5 次會自動登出，請確認後再試。"
        : "帳號或密碼錯誤，請確認後再試。";
    case "totp_required":
      return "這個帳號已開啟兩步驟驗證，請輸入驗證器上的 6 位數字，或一組備用碼。";
    case "totp_invalid":
      return "驗證碼不正確，請確認驗證器上的 6 位數字（或備用碼）後再試。";
    case "email_unverified":
      return "這個帳號還沒完成 email 驗證，請先點驗證信中的連結。";
    case "token_invalid":
      return "這個連結已失效或已經用過了，請重新申請。";
    case "auth_required":
      return "登入已失效，請重新登入。";
    case "company_missing":
      return "找不到這家公司，或你已經不是這家公司的成員。請切換到其他公司。";
    case "company_required":
      return "請先選擇要進入的公司。";
    case "invitation_email_mismatch":
      return "這份邀請是寄給另一個 email 的。請登出後，改用收到邀請的 email 登入。";
    case "account_exists":
      return "這個 email 已經有帳號了，請先登入，登入後就能接受邀請。";
    // ── 公司與成員 ──
    case "tax_id_invalid":
      return "統一編號不正確：請輸入公司登記的 8 位數字統一編號，再確認一次有沒有打錯。";
    case "tax_id_taken":
      return "這個統一編號已經有人建立過公司了。如果是你的公司，請公司負責人寄邀請給你。";
    case "single_company":
      return "這套系統只能建立一家公司，已經有公司了。請向公司負責人索取邀請。";
    case "name_invalid":
      return "名稱請填 1 到 100 個字。";
    case "industry_invalid":
      return "請選擇一個產業。";
    case "roles_invalid":
      return "請至少選一個角色。";
    case "last_owner":
      return "公司至少要留一位老闆。請先把另一位成員設為老闆，再調整這個人。";
    case "member_exists":
      return "這個 email 已經是成員了，直接調整他的角色就可以。";
    case "member_missing":
      return "找不到這位成員，可能已經被移除了。請重新整理。";
    case "invitation_missing":
    case "invite_missing":
      return "找不到這份邀請，可能已經撤回或被接受了。請重新整理。";
    case "permission_denied":
      return "你的角色沒有這項操作的權限，需要的話請找公司老闆幫忙。";
    // ── 記帳事務所與委任 ──
    case "engagement_state":
      return "這筆委任的狀態已經改變了，請重新整理後再操作。";
    case "engagement_missing":
      return "找不到這筆委任，請重新整理。";
    case "assignees_invalid":
      return "只能指派這家事務所的同仁。";
    case "firm_missing":
      return "找不到這家事務所，或你已經不是事務所的成員。";
    case "not_available_in_production":
      return "這個版本沒有提供這項功能。";
    // ── 客戶管理 ──
    case "record_archived":
      return "這筆資料已經封存了，要先還原才能修改。";
    case "record_not_archived":
      return "這筆資料沒有封存，不需要還原。";
    case "record_version_required":
      return "請重新整理後再修改這筆資料。";
    case "record_missing":
      return "找不到這筆資料，可能已經被刪除，請重新整理。";
    default:
      return err.message;
  }
}
