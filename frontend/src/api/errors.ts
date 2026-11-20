import type { ErrorBody } from "./types";

/**
 * API 錯誤的型別與回應解碼（純函式，沒有狀態、不碰工作階段）。
 * 一般前端的 `client.ts` 與平台後台的 `platformApi.ts` 共用；平台只匯入這支，不帶進一般前端的請求模組。
 */

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryAfterMs: number | null;
  /** 後端錯誤的結構化資訊（例如 record_stale 的 `current_version`）；沒有時為 null。 */
  readonly detail: Record<string, unknown> | null;

  constructor(
    status: number,
    code: string,
    message: string,
    retryAfterMs: number | null = null,
    detail: Record<string, unknown> | null = null,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.retryAfterMs = retryAfterMs;
    this.detail = detail;
  }
}

/** 由狀態碼、回應文字與 Retry-After 標頭組出 ApiError（fetch 與 XHR 共用）。 */
export function errorFrom(status: number, text: string, retryAfter: string | null): ApiError {
  let code = `http_${status}`;
  let message = `請求失敗（HTTP ${status}）`;
  let retryAfterMs: number | null = null;
  let detail: Record<string, unknown> | null = null;
  try {
    const data = JSON.parse(text) as Partial<ErrorBody> & { message?: string; code?: string };
    if (data?.error) {
      code = data.error.code || code;
      message = data.error.message || message;
      if (typeof data.error.retry_after_ms === "number") retryAfterMs = data.error.retry_after_ms;
      const d = data.error.detail;
      if (d && typeof d === "object" && !Array.isArray(d)) detail = d as Record<string, unknown>;
    } else {
      code = data?.code || code;
      message = data?.message || message;
    }
  } catch {
    // 非 JSON 回應（例如 nginx 的 502 頁面），使用預設訊息
  }
  if (retryAfterMs === null) {
    const seconds = retryAfter === null ? NaN : Number(retryAfter);
    if (Number.isFinite(seconds) && seconds >= 0) retryAfterMs = seconds * 1000;
  }
  return new ApiError(status, code, message, retryAfterMs, detail);
}

/** 把非 2xx 的 fetch 回應解成 ApiError（下載等非 JSON 請求也共用）。 */
export async function decodeError(res: Response): Promise<ApiError> {
  let text = "";
  try {
    text = await res.text();
  } catch {
    // 讀不到內容時沿用預設訊息
  }
  return errorFrom(res.status, text, res.headers.get("Retry-After"));
}
