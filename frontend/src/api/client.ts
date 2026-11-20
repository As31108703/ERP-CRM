import { ref } from "vue";
import type { AppMode, ErrorBody } from "./types";
import {
  clearPending,
  readPending,
  savePending,
  shouldClearPending,
  type MutateMethod,
  type PendingOperation,
} from "./pending";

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

/** 進行中的 API 請求數，頂部全域讀取進度條依此顯示。 */
export const inflight = ref(0);

interface Session {
  csrf: string;
  version: number;
}

let session: Session = { csrf: "", version: 0 };

/** 由 workspace store 在每次讀取 view 後更新，寫入請求依此帶上 csrf 與版本號。 */
export function setSession(next: Session): void {
  session = { ...next };
}

export function getSession(): Readonly<Session> {
  return session;
}

/**
 * 只換 csrf、保留版本號。正式模式的 csrf 在登入、切換／建立公司、接受邀請、以邀請建立帳號
 * 與修改密碼時輪換，一律以回應中的新值呼叫這裡。
 */
export function setCsrf(csrf: string): void {
  session = { ...session, csrf };
}

// ── 正式模式 ──
// 模式由 auth store 依 `/api/health` 設定；預設模擬模式，所有請求的行為與原本完全相同。
let mode: AppMode = "simulation";
let companyId: string | null = null;
let accountId: string | null = null;
let sessionId: string | null = null;
let authRequired: ((err: ApiError) => void) | null = null;
let companyMissing: ((err: ApiError, companyId: string | null) => void) | null = null;
let supportGrant: string | null = null;
let supportEnded: ((err: ApiError) => void) | null = null;
let readOnlyRefused: ((err: ApiError) => void) | null = null;

/** 上次未確認的寫入屬於另一個工作階段、帳號或公司時的說明（不重送，以免重複寫入或以別人的名義寫入）。 */
export const PENDING_UNVERIFIABLE = "上次操作的結果無法確認，請先檢查資料";

export function setMode(next: AppMode): void {
  mode = next;
}

export function getMode(): AppMode {
  return mode;
}

/** 正式模式目前登入的帳號（pending 記下它，換帳號後不重送）。 */
export function setAccountId(id: string | null): void {
  accountId = id;
}

/** 正式模式目前的工作階段 id（`/auth/me` 的 `session_id`，不是權杖）；pending 記下它，換了工作階段就不重送。 */
export function setSessionId(id: string | null): void {
  sessionId = id;
}

export function getSessionId(): string | null {
  return sessionId;
}

/** 正式模式目前操作的公司；之後每個請求都帶 `X-Company-Id`。 */
export function setCompanyId(id: string | null): void {
  companyId = id;
}

export function getCompanyId(): string | null {
  return companyId;
}

/**
 * 平台支援人員的檢視（支援模式，preflight R-27）：之後每個請求都另帶 `X-Support-Grant`（授權編號），
 * 後端以它與 `erpcrm_support` cookie 辨認唯讀的支援身分。null 表示不在支援模式。
 */
export function setSupportGrant(id: string | null): void {
  supportGrant = id;
}

export function getSupportGrant(): string | null {
  return supportGrant;
}

/**
 * 正式模式以公司為範圍的標頭（模擬模式或尚未選公司時為空）。下載等自行呼叫 fetch 的地方也用它。
 * 支援模式另帶 `X-Support-Grant`。
 */
export function companyHeaders(id: string | null = companyId): Record<string, string> {
  if (mode !== "production" || !id) return {};
  return supportGrant ? { "X-Company-Id": id, "X-Support-Grant": supportGrant } : { "X-Company-Id": id };
}

/**
 * 任何請求回 401 `auth_required`（未登入、工作階段過期或被作廢）時呼叫，由路由導向登入頁。
 * 其他 401（例如 `login_failed`：再次輸入的密碼錯誤）不算登出。
 */
export function onAuthRequired(handler: ((err: ApiError) => void) | null): void {
  authRequired = handler;
}

/** 正式模式請求回 404 `company_missing`（被移出公司、公司已封存）時呼叫，由路由重新讀取公司清單。 */
export function onCompanyMissing(handler: ((err: ApiError, companyId: string | null) => void) | null): void {
  companyMissing = handler;
}

/** 支援模式的請求回 404 `support_grant_missing`（授權到期、被撤銷或閒置太久）時呼叫，由路由結束支援檢視。 */
export function onSupportEnded(handler: ((err: ApiError) => void) | null): void {
  supportEnded = handler;
}

/** 寫入回 403 `read_only`（例如試用剛好到期）時呼叫，由上限狀態重新讀取 `/api/v1/limits`。 */
export function onReadOnlyRefused(handler: ((err: ApiError) => void) | null): void {
  readOnlyRefused = handler;
}

/**
 * 錯誤回應的共用處理：401 `auth_required` 與 404 `company_missing` 交給路由註冊的處理函式；
 * 支援模式的 404 `support_grant_missing` 結束支援檢視；403 `read_only` 讓唯讀狀態重新讀取。
 * 自行呼叫 fetch 的地方（下載、讀取文字）也要經過這裡。
 */
export function notify(err: ApiError): ApiError {
  if (err.status === 401 && err.code === "auth_required") authRequired?.(err);
  else if (mode === "production" && supportGrant && err.status === 404 && err.code === "support_grant_missing") supportEnded?.(err);
  else if (mode === "production" && err.status === 404 && err.code === "company_missing") companyMissing?.(err, companyId);
  else if (mode === "production" && err.status === 403 && err.code === "read_only") readOnlyRefused?.(err);
  return err;
}

/** 下載等自行呼叫 fetch 的 GET：模擬模式只帶 credentials（與原本相同），正式模式另帶 `X-Company-Id`。 */
export function plainGetInit(): RequestInit {
  const headers = companyHeaders();
  return Object.keys(headers).length ? { credentials: "same-origin", headers } : { credentials: "same-origin" };
}

/**
 * 換帳號、登出、工作階段失效或換公司時呼叫：上次未確認的寫入不能再重送，直接清掉。
 * 回傳是否真的清掉了一筆（呼叫端據此提示「上次操作的結果無法確認」）。
 */
export function dropPending(): boolean {
  const had = readPending() !== null;
  clearPending();
  return had;
}

function newKey(): string {
  return crypto.randomUUID();
}

/** 由狀態碼、回應文字與 Retry-After 標頭組出 ApiError（fetch 與 XHR 共用）。 */
function errorFrom(status: number, text: string, retryAfter: string | null): ApiError {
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

async function request<T>(path: string, init: RequestInit): Promise<T> {
  inflight.value++;
  try {
    let res: Response;
    try {
      res = await fetch(path, { credentials: "same-origin", ...init });
    } catch {
      throw new ApiError(0, "network_error", "無法連線到伺服器，請確認網路後再試。");
    }
    if (!res.ok) throw notify(await decodeError(res));
    if (res.status === 204) return undefined as T;
    try {
      return (await res.json()) as T;
    } catch {
      throw new ApiError(res.status, "invalid_response", "伺服器回應格式不正確。");
    }
  } finally {
    inflight.value--;
  }
}

export function get<T>(path: string): Promise<T> {
  return request<T>(path, { method: "GET", headers: { Accept: "application/json", ...companyHeaders() } });
}

/**
 * 寫入請求的共用標頭。fetch 與 XHR 上傳都由此產生。
 * - 模擬模式：csrf、冪等鍵、`If-Match-Version`（工作區版本）。
 * - 正式模式：csrf、冪等鍵、`X-Company-Id`；修改既有紀錄時另帶 `If-Match-Record`（紀錄的 row_version），
 *   不送 `If-Match-Version`。
 */
function writeHeaders(op: PendingOperation): Record<string, string> {
  const base = {
    Accept: "application/json",
    "Content-Type": "application/json",
    "x-csrf-token": session.csrf,
    "Idempotency-Key": op.key,
  };
  if (mode !== "production") return { ...base, "If-Match-Version": String(op.version) };
  return {
    ...base,
    ...companyHeaders(op.companyId ?? companyId),
    ...(op.recordVersion !== undefined ? { "If-Match-Record": String(op.recordVersion) } : {}),
  };
}

/** 寫入結果確定後依 F§9 規則清除或保留 pending；成功時清除。 */
async function settle<T>(call: Promise<T>): Promise<T> {
  try {
    const data = await call;
    clearPending();
    return data;
  } catch (err) {
    const status = err instanceof ApiError ? err.status : 0;
    const code = err instanceof ApiError ? err.code : "network_error";
    if (shouldClearPending(status, code)) clearPending();
    throw err;
  }
}

/** csrf 重新取得後仍不被接受時的說明（例如這個分頁已被別的分頁登出或換了帳號）。 */
export const CSRF_STALE = "這個分頁的登入資訊已過期，請重新整理";
const ME_PATH = "/api/v1/auth/me";

function csrfStale(): ApiError {
  return new ApiError(403, "csrf_invalid", CSRF_STALE);
}

function isCsrfInvalid(err: unknown): boolean {
  return err instanceof ApiError && err.status === 403 && err.code === "csrf_invalid";
}

function sendOnce<T>(op: PendingOperation): Promise<T> {
  return request<T>(op.path, { method: op.method, headers: writeHeaders(op), body: JSON.stringify(op.body ?? {}) });
}

/**
 * 正式模式的寫入收到 403 `csrf_invalid`（另一個分頁切換公司或改密碼，csrf 已經輪換）：
 * 以 `GET /auth/me` 取得目前的 csrf 與工作階段 id，以同一份內容重送一次（`send` 每次呼叫都
 * 重新讀取目前的 csrf）。只重送一次；再失敗、或登入的帳號已經不是送出時的帳號
 * （`sentBy`；送出時尚未登入則不比對），就以白話說明請使用者重新整理。
 * `onRefreshed` 在重送之前呼叫（例如把 pending 改記新的工作階段 id）。
 */
async function withCsrfRefresh<T>(send: () => Promise<T>, sentBy: string | undefined, onRefreshed?: () => void): Promise<T> {
  try {
    return await send();
  } catch (err) {
    if (mode !== "production" || !isCsrfInvalid(err)) throw err;
  }
  let fresh: { csrf?: unknown; session_id?: unknown; account?: { id?: unknown } | null };
  try {
    fresh = await get<typeof fresh>(ME_PATH);
  } catch (err) {
    // 401 已由 notify 導向登入頁；其他失敗一律請使用者重新整理
    if (err instanceof ApiError && err.status === 401) throw err;
    throw csrfStale();
  }
  if (typeof fresh?.csrf !== "string" || !fresh.csrf || (sentBy !== undefined && fresh.account?.id !== sentBy)) {
    throw csrfStale();
  }
  setCsrf(fresh.csrf);
  // 另一個分頁改密碼時工作階段也換了：之後的 pending 以新的工作階段為準
  if (typeof fresh.session_id === "string") setSessionId(fresh.session_id);
  onRefreshed?.();
  try {
    return await send();
  } catch (err) {
    throw isCsrfInvalid(err) ? csrfStale() : err;
  }
}

/** 寫入（mutate、retryPending）的 csrf 補救：重送前把 pending 改記新的工作階段 id。 */
function sendWithCsrfRefresh<T>(op: PendingOperation): Promise<T> {
  return withCsrfRefresh(
    () => sendOnce<T>(op),
    op.accountId,
    () => {
      if (op.sessionId === undefined || !sessionId) return;
      op.sessionId = sessionId;
      // 只在 pending 仍是這一筆時改寫（超過上限而未保存的不補存）
      if (readPending()?.key === op.key) savePending(op);
    },
  );
}

/** 帳號、偏好等不存 pending 的寫入：送出時登入的帳號（正式模式；未登入時不比對）。 */
function currentAccount(): string | undefined {
  return mode === "production" && accountId ? accountId : undefined;
}

function send<T>(op: PendingOperation): Promise<T> {
  return settle(sendWithCsrfRefresh<T>(op));
}

export interface MutateOptions {
  /** 正式模式修改既有紀錄時，被修改紀錄的 row_version（送 `If-Match-Record`）；模擬模式忽略。 */
  recordVersion?: number;
}

/** 寫入請求：送出前先把操作存成 pending，結果確定後依 F§9 規則清除或保留。 */
export function mutate<T>(method: MutateMethod, path: string, body: unknown, options: MutateOptions = {}): Promise<T> {
  return send<T>(prepare(method, path, body, options));
}

function prepare(method: MutateMethod, path: string, body: unknown, options: MutateOptions = {}): PendingOperation {
  const op: PendingOperation = { key: newKey(), method, path, body, version: session.version };
  if (mode === "production") {
    // 重送時沿用原本的公司與紀錄版本（收據以公司為範圍）
    if (companyId) op.companyId = companyId;
    if (accountId) op.accountId = accountId;
    if (sessionId) op.sessionId = sessionId;
    if (options.recordVersion !== undefined) op.recordVersion = options.recordVersion;
  }
  // 超過 pending 上限（32 KiB，例如備份匯入）時不保存，結果仍依同一套規則處理
  savePending(op);
  return op;
}

/**
 * 偏好寫入（例如教學路線的開始、暫停與閱讀位置）：只帶 csrf，不帶冪等鍵與版本號，
 * 不存 pending，也不會改變工作區版本。csrf 補救與 `accountWrite` 相同。
 */
export function preference<T>(method: MutateMethod, path: string, body: unknown): Promise<T> {
  const payload = JSON.stringify(body ?? {});
  const company = companyHeaders();
  const send = () =>
    request<T>(path, {
      method,
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "x-csrf-token": session.csrf,
        ...company,
      },
      body: payload,
    });
  return withCsrfRefresh(send, currentAccount());
}

/**
 * 回應不是 JSON 的寫入（例如列印託運單標籤：後端回 HTML 或 PDF，並記下列印時間）：帶 csrf、冪等鍵與公司，
 * 不存 pending（重按一次只是再列印一次）；非 2xx 時解出 ApiError。成功回傳內容與 Content-Type。
 */
export async function postForBlob(path: string, body: unknown): Promise<{ blob: Blob; type: string }> {
  const payload = JSON.stringify(body ?? {});
  const key = newKey();
  const send = async () => {
    inflight.value++;
    try {
      let res: Response;
      try {
        res = await fetch(path, {
          method: "POST",
          credentials: "same-origin",
          headers: { Accept: "*/*", "Content-Type": "application/json", "x-csrf-token": session.csrf, "Idempotency-Key": key, ...companyHeaders() },
          body: payload,
        });
      } catch {
        throw new ApiError(0, "network_error", "無法連線到伺服器，請確認網路後再試。");
      }
      if (!res.ok) throw notify(await decodeError(res));
      try {
        return { blob: await res.blob(), type: res.headers.get("Content-Type") ?? "" };
      } catch {
        throw new ApiError(res.status, "invalid_response", "內容讀取失敗，請再試一次。");
      }
    } finally {
      inflight.value--;
    }
  };
  return withCsrfRefresh(send, currentAccount());
}

/**
 * 正式模式帳號層級的寫入（登入、註冊、改密碼、建立／切換公司、接受邀請）：只帶 csrf
 * （沒有工作階段的路由後端不檢查），不帶冪等鍵、版本號與公司，也不存 pending。
 * 收到 403 `csrf_invalid` 時取得新的 csrf 後以同一份內容重送一次（見 `withCsrfRefresh`）。
 */
export function accountPost<T>(path: string, body: unknown = {}): Promise<T> {
  return accountWrite<T>("POST", path, body);
}

/** 帳號層級的寫入（例如事務所端移除同仁的 DELETE、修改顯示名稱的 PATCH）：與 `accountPost` 相同，只帶 csrf。 */
export function accountWrite<T>(method: "POST" | "PATCH" | "DELETE", path: string, body: unknown = {}): Promise<T> {
  const payload = JSON.stringify(body ?? {});
  const send = () => {
    const headers: Record<string, string> = { Accept: "application/json", "Content-Type": "application/json" };
    if (session.csrf) headers["x-csrf-token"] = session.csrf;
    return request<T>(path, { method, headers, body: payload });
  };
  return withCsrfRefresh(send, currentAccount());
}

export interface UploadHandlers {
  /** 上傳進度（位元組）；瀏覽器無法計算總量時 total 為 0。 */
  onProgress?: (loaded: number, total: number) => void;
  /** 內容已全部送出，接下來等待伺服器驗證。 */
  onUploaded?: () => void;
}

/**
 * 大型寫入（備份匯入）：以 XHR 送出以取得上傳進度。標頭、pending 與錯誤解碼
 * 與 `mutate` 相同；回應 2xx 才算成功。
 */
export function upload<T>(method: MutateMethod, path: string, body: unknown, handlers: UploadHandlers = {}): Promise<T> {
  const op = prepare(method, path, body);
  const payload = JSON.stringify(op.body ?? {});
  inflight.value++;
  const call = new Promise<T>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(op.method, op.path);
    xhr.withCredentials = true;
    for (const [name, value] of Object.entries(writeHeaders(op))) xhr.setRequestHeader(name, value);
    xhr.upload.onprogress = (e: ProgressEvent) => {
      handlers.onProgress?.(e.loaded, e.lengthComputable ? e.total : 0);
    };
    xhr.upload.onload = () => handlers.onUploaded?.();
    xhr.onload = () => {
      if (xhr.status < 200 || xhr.status >= 300) {
        reject(notify(errorFrom(xhr.status, xhr.responseText, xhr.getResponseHeader("Retry-After"))));
        return;
      }
      if (xhr.status === 204 || xhr.responseText === "") {
        resolve(undefined as T);
        return;
      }
      try {
        resolve(JSON.parse(xhr.responseText) as T);
      } catch {
        reject(new ApiError(xhr.status, "invalid_response", "伺服器回應格式不正確。"));
      }
    };
    xhr.onerror = () => reject(new ApiError(0, "network_error", "無法連線到伺服器，請確認網路後再試。"));
    xhr.onabort = xhr.onerror;
    xhr.send(payload);
  });
  return settle(call).finally(() => {
    inflight.value--;
  });
}

/** 以同一把 Idempotency-Key、同一份內容與版本號重送上次未確認的操作；沒有時回傳 null。 */
export async function retryPending<T>(): Promise<T | null> {
  const op = readPending();
  if (!op) return null;
  // 正式模式：只在同一個帳號、同一個工作階段、同一家公司重送；其他情況收據不在這個範圍，重送會變成重複寫入
  if (
    mode === "production" &&
    (!op.accountId || op.accountId !== accountId || (op.sessionId ?? null) !== sessionId || (op.companyId ?? null) !== companyId)
  ) {
    clearPending();
    throw new ApiError(0, "pending_unverifiable", `${PENDING_UNVERIFIABLE}。`);
  }
  return send<T>(op);
}

/**
 * 內容含個資的寫入與讀取（SP6 Task 22：個資請求的查找鍵、停止利用、顯示完整個資）：帶 csrf、冪等鍵與
 * 公司，與 `mutate` 相同，但**不存成 pending**（sessionStorage 不留下查找鍵或當事人資料），也不動到
 * 其他操作的 pending。結果不明時請使用者再按一次（查找是讀取；匯出會另產生一份；停止利用重做也一樣）。
 */
export function mutateTransient<T>(method: MutateMethod, path: string, body: unknown): Promise<T> {
  const op: PendingOperation = { key: newKey(), method, path, body, version: session.version };
  if (mode === "production") {
    if (companyId) op.companyId = companyId;
    if (accountId) op.accountId = accountId;
    if (sessionId) op.sessionId = sessionId;
  }
  return sendWithCsrfRefresh<T>(op);
}
