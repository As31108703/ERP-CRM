import { ApiError, decodeError } from "../../../api/client";
import type { OpenErrorCode } from "../../../api/types";

/**
 * 公開文件頁的讀取（不需要登入）：錯誤代碼表（`GET /api/open/v1/errors`，SP5 R-25）與 OpenAPI 規格。
 * 錯誤代碼、狀態碼、標題與修正方式都來自後端的 `open_api/errors.py`，前端不另存一份；
 * 文件頁以 `error-<code>` 當每個錯誤的錨點（後端的 `doc_url` 是 `/#/developers?error=<code>`，R-23）。
 * 開放 API 不使用登入的 cookie，也不帶公司標頭。
 */
export const OPEN_API_BASE = "/api/open/v1";
export const ERRORS_PATH = `${OPEN_API_BASE}/errors`;
export const OPENAPI_PATH = `${OPEN_API_BASE}/openapi.json`;

export async function publicGet<T>(path: string): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, { method: "GET", credentials: "omit", headers: { Accept: "application/json" } });
  } catch {
    throw new ApiError(0, "network_error", "無法連線到伺服器，請確認網路後再試。");
  }
  if (!res.ok) throw await decodeError(res);
  try {
    return (await res.json()) as T;
  } catch {
    throw new ApiError(res.status, "invalid_response", "伺服器回應格式不正確。");
  }
}

/** 錯誤代碼的錨點 id（`#/developers?error=<code>` 捲到這裡）。 */
export function errorAnchor(code: string): string {
  return `error-${code}`;
}

export async function fetchErrorCodes(): Promise<OpenErrorCode[]> {
  const res = await publicGet<OpenErrorCode[] | { items?: OpenErrorCode[] }>(ERRORS_PATH);
  return Array.isArray(res) ? res : (res.items ?? []);
}

/** OpenAPI 規格裡文件頁會用到的部分。 */
export interface OpenApiOperation {
  summary?: string;
  description?: string;
  security?: Record<string, string[]>[];
}
export interface OpenApiDoc {
  paths?: Record<string, Record<string, OpenApiOperation>>;
}
export interface Endpoint {
  method: string;
  path: string;
  summary: string;
  description: string;
  scopes: string[];
}

const METHODS = ["get", "post", "put", "patch", "delete"];

/** 把 OpenAPI 的 `paths` 攤成端點清單（方法、完整路徑、說明與需要的權限範圍），照規格裡的順序。 */
export function endpointsOf(doc: OpenApiDoc): Endpoint[] {
  const out: Endpoint[] = [];
  for (const [path, ops] of Object.entries(doc.paths ?? {})) {
    for (const [method, op] of Object.entries(ops ?? {})) {
      if (!METHODS.includes(method) || !op || typeof op !== "object") continue;
      const scopes = [...new Set((op.security ?? []).flatMap((s) => Object.values(s ?? {}).flat()))];
      out.push({ method: method.toUpperCase(), path: `${OPEN_API_BASE}${path}`, summary: op.summary ?? "", description: op.description ?? "", scopes });
    }
  }
  return out;
}

export async function fetchEndpoints(): Promise<Endpoint[]> {
  return endpointsOf(await publicGet<OpenApiDoc>(OPENAPI_PATH));
}
