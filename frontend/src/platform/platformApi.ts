import { shallowRef } from "vue";
import { ApiError, decodeError } from "../api/errors";
import { formatTwd } from "../lib/twd";

/**
 * 平台管理後台的 API（`/api/v1/platform/…`，子專案 6 Task 11、12）。
 *
 * 與一般使用者的前端完全分開：自己的工作階段（cookie `erpcrm_platform`，Path `/api/v1/platform`，
 * 由後端設定）、自己的 csrf 與營運人員狀態，不使用一般前端的 store、`/auth/me` 或公司標頭。
 * 只沿用 `api/errors.ts` 的 `ApiError` 與錯誤回應的解碼（純函式，不碰一般前端的工作階段與請求模組）。
 *
 * - 讀取：`get`。
 * - 寫入：`write` 一律帶 `X-CSRF-Token` 與新的 `Idempotency-Key`；回應 `{result, replayed}`。
 *   - 401 `platform_reauth_required`（敏感操作，5 分鐘內沒有輸入過驗證碼）：開重新驗證對話框，
 *     通過後以同一把 key、同一份內容重送一次；
 *   - 403 `csrf_invalid`（另一個分頁重新登入過）：以 `GET /me` 取得新的 csrf 後重送一次；
 *     `/me` 回來的已經是另一位營運人員時不重送（不能以別人的名義寫入），交給路由回到登入頁。
 *   重新驗證與登出也有同樣的 csrf 補救。
 * - 已登入時任何請求回 401 `platform_auth_required`（閒置太久、被停用或登出）：交給路由回到登入頁。
 * 錯誤訊息一律照登後端（`ApiError.message`）。
 */

export const PLATFORM_BASE = "/api/v1/platform";

export const PLATFORM_API = {
  login: `${PLATFORM_BASE}/auth/login`,
  reauth: `${PLATFORM_BASE}/auth/reauth`,
  logout: `${PLATFORM_BASE}/auth/logout`,
  acceptSetup: `${PLATFORM_BASE}/auth/accept/setup`,
  accept: `${PLATFORM_BASE}/auth/accept`,
  me: `${PLATFORM_BASE}/me`,
  companies: `${PLATFORM_BASE}/companies`,
  company: (id: string) => `${PLATFORM_BASE}/companies/${encodeURIComponent(id)}`,
  companyAction: (id: string, action: "plan" | "extend-trial" | "suspend" | "unsuspend") =>
    `${PLATFORM_BASE}/companies/${encodeURIComponent(id)}/${action}`,
  bills: `${PLATFORM_BASE}/bills`,
  issueBill: `${PLATFORM_BASE}/bills/issue`,
  billAction: (id: string, action: "mark-paid" | "void") => `${PLATFORM_BASE}/bills/${encodeURIComponent(id)}/${action}`,
  plans: `${PLATFORM_BASE}/plans`,
  plan: (code: string) => `${PLATFORM_BASE}/plans/${encodeURIComponent(code)}`,
  operators: `${PLATFORM_BASE}/operators`,
  disableOperator: (id: string) => `${PLATFORM_BASE}/operators/${encodeURIComponent(id)}/disable`,
  health: `${PLATFORM_BASE}/health`,
  supportGrants: `${PLATFORM_BASE}/support/grants`,
  enterSupport: (id: number) => `${PLATFORM_BASE}/support/grants/${id}/enter`,
} as const;

/** 能力（後端權限表 `GET /me` 的 `capabilities`，preflight R-28）：畫面依此顯示或隱藏操作。 */
export const CAP = {
  companiesRead: "companies.read",
  companiesManage: "companies.manage",
  billsManage: "bills.manage",
  plansManage: "plans.manage",
  operatorsManage: "operators.manage",
  healthRead: "health.read",
  supportView: "support.view",
  // 子專案 6 Task 21／23：條款發布、個資事故、統一編號申請（管理員）
  legalManage: "legal.manage",
  incidentsManage: "incidents.manage",
  taxIdClaimsManage: "tax_id_claims.manage",
} as const;

// ── 回應型別 ──

export interface Option {
  value: string;
  label: string;
}

export interface PlatformOperator {
  id: string;
  email: string;
  display_name: string;
  role: string;
  role_label: string;
  capabilities: string[];
}

export interface PlatformMe extends PlatformOperator {
  csrf: string;
}

export interface CollectionLabel {
  name: string;
  label: string;
}

export interface PlatformCompany {
  id: string;
  name: string;
  tax_id: string;
  plan_code: string | null;
  plan_name: string | null;
  status: string | null;
  status_label: string | null;
  read_only_reason: string | null;
  members: number;
  usage: Record<string, number>;
  last_activity_at: string | null;
  created_at: string;
}

export interface CompaniesPage {
  items: PlatformCompany[];
  next_cursor: string | null;
  status_options: Option[];
  collections: CollectionLabel[];
}

export interface PlatformBill {
  id: string;
  company_id: string;
  company_name?: string | null;
  period_start: string;
  period_end: string;
  plan_code: string;
  plan_name: string | null;
  cycle: string;
  extra_seats: number;
  amount_net: number;
  tax: number;
  total: number;
  status: string;
  status_label: string;
  due_date: string;
  paid_at: string | null;
  payment_ref: string | null;
  einvoice_no: string | null;
  issued_at: string;
  voided_reason: string | null;
}

export interface BillsPage {
  items: PlatformBill[];
  next_cursor: string | null;
  status_options: Option[];
}

export interface PlatformSubscription {
  plan_code: string;
  cycle: string;
  cycle_label: string;
  extra_seats: number;
  status: string;
  status_label: string;
  trial_ends_at: string | null;
  current_period_start: string | null;
  current_period_end: string | null;
  grace_ends_at: string | null;
  cancel_requested_at: string | null;
  read_only_until: string | null;
  purge_after: string | null;
  pending_plan_code: string | null;
  suspended_reason: string | null;
}

export interface CompanyDetail extends PlatformCompany {
  subscription: PlatformSubscription | null;
  bills: PlatformBill[];
  owners: { email: string }[];
  collections: CollectionLabel[];
  cycle_options: Option[];
  /** 延長試用可以填的天數範圍（後端的檢查）。 */
  extend_trial_days: { min: number; max: number };
}

export interface PlatformPlan {
  code: string;
  name: string;
  monthly_price: number;
  yearly_price: number;
  extra_seat_monthly_price: number;
  extra_seat_yearly_price: number;
  seats: number | null;
  record_limit: number | null;
  rate_limit_per_minute: number;
  modules: string[];
  module_labels: string[];
  api_keys: number | null;
  active: boolean;
  sort: number;
}

export interface PlansView {
  plans: PlatformPlan[];
  modules: { code: string; label: string }[];
}

export interface OperatorRow {
  id: string;
  email: string;
  display_name: string;
  role: string;
  role_label: string;
  disabled_at: string | null;
  created_at: string;
}

export interface InviteRow {
  id: string;
  email: string;
  role: string;
  role_label: string;
  expires_at: string;
  created_at: string;
}

export interface OperatorsView {
  operators: OperatorRow[];
  invites: InviteRow[];
  role_options: Option[];
}

/** 最近一次還原演練（Task 18）：文字都由後端提供，畫面照登。 */
export interface RestoreDrillView {
  /** none：從來沒有演練過（沒有項目，但有提醒）。 */
  status: "ok" | "failed" | "none";
  status_label: string;
  message: string;
  /** 提醒（48 小時內沒有成功的演練、備份沒有加密）；沒有時是空陣列。 */
  warnings: string[];
  finished_at: string | null;
  last_ok_at: string | null;
  items: { label: string; value: string }[];
}

export interface HealthView {
  jobs: { kind: string; queued: number; oldest_age_seconds: number }[];
  consumers: { name: string; max_lag: number; failures_24h: number }[];
  restore_drill: RestoreDrillView | null;
  error_rate_5m: number | null;
}

export interface PlatformSupportGrant {
  id: number;
  company_id: string;
  company_name: string;
  expires_at: string;
}

export interface WriteResult<R = Record<string, unknown>> {
  result: R;
  replayed: boolean;
}

// ── 營運人員與工作階段（只在記憶體） ──

let csrf = "";
/** 目前登入的營運人員（沒有 csrf）；未登入時 null。 */
export const operator = shallowRef<PlatformOperator | null>(null);

/** 登入或 `GET /me` 之後記下營運人員與 csrf；登出或工作階段失效時傳 null。 */
export function setOperator(me: PlatformMe | null): void {
  csrf = me?.csrf ?? "";
  if (!me) {
    operator.value = null;
    return;
  }
  const { csrf: _csrf, ...rest } = me;
  operator.value = rest;
}

export function can(capability: string): boolean {
  return operator.value?.capabilities.includes(capability) ?? false;
}

let authLost: ((err: ApiError) => void) | null = null;

/** 已登入時請求回 401 `platform_auth_required`：由路由清掉營運人員並回到登入頁。 */
export function onAuthLost(handler: ((err: ApiError) => void) | null): void {
  authLost = handler;
}

/** 重新驗證的請求：對話框顯示後端的說明，通過時 `resolve(true)`、取消時 `resolve(false)`。 */
export interface ReauthRequest {
  message: string;
  resolve: (ok: boolean) => void;
}

export const reauthRequest = shallowRef<ReauthRequest | null>(null);
let reauthPending: Promise<boolean> | null = null;

/** 開重新驗證對話框；同時有多個請求要重新驗證時共用同一個對話框。 */
export function askReauth(message: string): Promise<boolean> {
  if (reauthPending) return reauthPending;
  reauthPending = new Promise<boolean>((resolve) => {
    reauthRequest.value = {
      message,
      resolve: (ok) => {
        reauthRequest.value = null;
        reauthPending = null;
        resolve(ok);
      },
    };
  });
  return reauthPending;
}

// ── 請求 ──

const NETWORK = "無法連線到伺服器，請確認網路後再試。";

async function request<T>(path: string, init: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, { credentials: "same-origin", ...init });
  } catch {
    throw new ApiError(0, "network_error", NETWORK);
  }
  if (!res.ok) {
    const err = await decodeError(res);
    if (err.status === 401 && err.code === "platform_auth_required" && operator.value) authLost?.(err);
    throw err;
  }
  try {
    return (await res.json()) as T;
  } catch {
    throw new ApiError(res.status, "invalid_response", "伺服器回應格式不正確。");
  }
}

/** 讀取；`query` 的空值不送。 */
export function get<T>(path: string, query: Record<string, string | null | undefined> = {}): Promise<T> {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) if (v) params.set(k, v);
  const qs = params.toString();
  return request<T>(qs ? `${path}?${qs}` : path, { method: "GET", headers: { Accept: "application/json" } });
}

function post<T>(path: string, body: unknown, headers: Record<string, string> = {}): Promise<T> {
  return request<T>(path, {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body ?? {}),
  });
}

function isCode(err: unknown, status: number, code: string): err is ApiError {
  return err instanceof ApiError && err.status === status && err.code === code;
}

/** 目前的營運人員（重新整理頁面後取回 csrf 與能力）。 */
export async function fetchMe(): Promise<PlatformOperator> {
  const me = await get<PlatformMe>(PLATFORM_API.me);
  setOperator(me);
  return operator.value as PlatformOperator;
}

/** 換 csrf 時發現這個瀏覽器已經登入成另一位營運人員（另一個分頁重新登入）。 */
export const OPERATOR_CHANGED = "這個瀏覽器已經改用另一位營運人員登入，剛才的操作沒有送出。請重新登入。";

/**
 * 403 `csrf_invalid` 的補救：以 `GET /me` 取得新的 csrf。只有還是同一位營運人員時才採用並回傳 true；
 * 已經換人時不採用，清掉這個分頁的營運人員並交給路由回到登入頁，回傳 false（呼叫端不重送）。
 */
async function refreshCsrf(): Promise<boolean> {
  const before = operator.value?.id;
  const me = await get<PlatformMe>(PLATFORM_API.me);
  if (!before || me.id !== before) {
    authLost?.(new ApiError(401, "platform_auth_required", OPERATOR_CHANGED));
    setOperator(null);
    return false;
  }
  setOperator(me);
  return true;
}

/** 帶 csrf 的請求遇到 403 `csrf_invalid` 時換 csrf 後重送一次；換了人就丟出說明，不重送。 */
async function withCsrfRefresh<T>(send: () => Promise<T>): Promise<T> {
  try {
    return await send();
  } catch (err) {
    if (!isCode(err, 403, "csrf_invalid")) throw err;
    if (!(await refreshCsrf())) throw new ApiError(403, "operator_changed", OPERATOR_CHANGED);
    return send();
  }
}

export async function login(email: string, password: string, totp: string): Promise<PlatformOperator> {
  const me = await post<PlatformMe>(PLATFORM_API.login, { email, password, totp });
  setOperator(me);
  return operator.value as PlatformOperator;
}

export function reauth(totp: string): Promise<{ reauth_until: string }> {
  return withCsrfRefresh(() => post(PLATFORM_API.reauth, { totp }, { "X-CSRF-Token": csrf }));
}

/** 登出：csrf 已經輪換時換 csrf 後再登出一次；不論結果都清掉這個分頁的營運人員。 */
export async function logout(): Promise<void> {
  try {
    await withCsrfRefresh(() => post(PLATFORM_API.logout, {}, { "X-CSRF-Token": csrf }));
  } finally {
    setOperator(null);
  }
}

export function acceptSetup(token: string): Promise<{ email: string; role: string; role_label: string; secret_uri: string }> {
  return post(PLATFORM_API.acceptSetup, { token });
}

export function acceptInvite(body: { token: string; password: string; totp: string; display_name?: string }): Promise<{ email: string; role: string }> {
  return post(PLATFORM_API.accept, body);
}

/**
 * 管理寫入：帶 csrf 與 `Idempotency-Key`。敏感操作要重新驗證時開對話框，通過後以同一把 key 重送一次；
 * csrf 已經輪換時取得新的 csrf 後重送一次。
 */
export async function write<R = Record<string, unknown>>(method: "POST" | "PATCH", path: string, body: unknown = {}): Promise<WriteResult<R>> {
  const key = crypto.randomUUID();
  const payload = JSON.stringify(body ?? {});
  const send = () =>
    request<WriteResult<R>>(path, {
      method,
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf,
        "Idempotency-Key": key,
      },
      body: payload,
    });
  try {
    return await withCsrfRefresh(send);
  } catch (err) {
    if (!isCode(err, 401, "platform_reauth_required")) throw err;
    if (!(await askReauth(err.message))) throw err;
    return send();
  }
}

/**
 * 支援授權的進入：帶 csrf，回應 `{grant_id, company_id, url, app_url}`（一次性入口，60 秒）。
 * `app_url` 是一般使用者前端（`APP__PUBLIC_URL`）上的絕對網址；平台後台在自己的網域，
 * 支援檢視必須開在一般前端的網域，不能與平台後台同一個 origin。
 */
export function enterSupport(id: number): Promise<{ url: string; app_url: string | null }> {
  return withCsrfRefresh(() => post<{ url: string; app_url: string | null }>(PLATFORM_API.enterSupport(id), {}, { "X-CSRF-Token": csrf }));
}

/** 支援檢視要開的網址：後端的 `app_url`；沒有時（未設定 `APP__PUBLIC_URL`）才以目前的網域開 `url`。 */
export function supportEntryUrl(res: { url: string; app_url: string | null }, origin: string = window.location.origin): string {
  return res.app_url ?? new URL(res.url, origin).href;
}

/** 錯誤的畫面文字：照登後端的訊息。 */
export function errorText(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  return "發生錯誤，請重新整理後再試。";
}

// ── 邀請連結的權杖 ──

/** 接受邀請頁的路徑（後端寄出的連結 `/platform/accept-invite#token=…`）。 */
export const ACCEPT_PATH = "/platform/accept-invite";
const TOKEN_PATTERN = /^[A-Za-z0-9_-]{16,256}$/;
let inviteToken: string | null = null;

/**
 * 建立路由之前（main.ts）從網址片段取出邀請權杖、只存在記憶體，並以 `replaceState` 從網址移除。
 * 不是接受邀請頁時不做事。回傳是否取到權杖。
 */
export function captureInviteToken(loc: Location = window.location, hist: History = window.history): boolean {
  const path = loc.pathname.replace(/\/+$/, "");
  if (path !== ACCEPT_PATH || !loc.hash) return false;
  const token = new URLSearchParams(loc.hash.replace(/^#/, "")).get("token") ?? "";
  hist.replaceState(null, "", `${ACCEPT_PATH}${loc.search}`);
  inviteToken = TOKEN_PATTERN.test(token) ? token : null;
  return inviteToken !== null;
}

export function peekInviteToken(): string | null {
  return inviteToken;
}

/** 權杖已使用或確定失效時清除。 */
export function clearInviteToken(): void {
  inviteToken = null;
}

/** 測試用：直接放入權杖。 */
export function holdInviteToken(token: string | null): void {
  inviteToken = token;
}

// ── 顯示 ──

/** 整數元 → 「NT$ 1,234」；缺值顯示「—」。 */
export function money(dollars: number | null | undefined): string {
  return typeof dollars === "number" && Number.isSafeInteger(dollars) ? formatTwd(dollars) : "—";
}

/** `YYYY-MM-DD` → 「YYYY/M/D」；缺值顯示「—」。 */
export function dayText(value: string | null | undefined): string {
  const m = typeof value === "string" ? /^(\d{4})-(\d{2})-(\d{2})/.exec(value) : null;
  return m ? `${m[1]}/${Number(m[2])}/${Number(m[3])}` : "—";
}

// ── 子專案 6 Task 23：個資事故、條款發布、統一編號申請 ──

export const LAUNCH_API = {
  incidents: `${PLATFORM_BASE}/incidents`,
  incident: (id: number | string) => `${PLATFORM_BASE}/incidents/${encodeURIComponent(String(id))}`,
  incidentAction: (id: number | string, action: "events" | "companies" | "notice-drafts" | "export") =>
    `${PLATFORM_BASE}/incidents/${encodeURIComponent(String(id))}/${action}`,
  legal: `${PLATFORM_BASE}/legal`,
  legalVersion: (kind: string, version: number) => `${PLATFORM_BASE}/legal/${encodeURIComponent(kind)}/${version}`,
  taxIdClaims: `${PLATFORM_BASE}/tax-id-claims`,
  taxIdClaimAction: (id: number, action: "release" | "reject") => `${PLATFORM_BASE}/tax-id-claims/${id}/${action}`,
} as const;

export interface IncidentBase {
  id: number;
  detected_at: string;
  aware_at: string;
  deadline_at: string;
  /** 距離 72 小時截止還剩幾小時（無條件進位；逾時為 0 或負數；已結案為 null）。 */
  hours_left: number | null;
  /** 倒數的白話說明（後端給，例如「還剩 5 小時」「已逾期 2 小時」）；已結案為 null。 */
  deadline_text: string | null;
  /** 已過 72 小時期限（後端判斷；已結案為 false）。 */
  overdue: boolean;
  discovery: string;
  data_categories: string[];
  estimated_records: number | null;
  measures: string;
  status: string;
  status_label: string;
  created_at: string;
}

export interface IncidentRow extends IncidentBase {
  /** 受影響公司的家數。 */
  companies: number;
}

export interface IncidentsView {
  items: IncidentRow[];
  status_options: Option[];
}

export interface IncidentDetail extends IncidentBase {
  companies: { id: string; name: string; tax_id: string }[];
  events: { at: string; note: string; by: string | null }[];
  status_options: Option[];
}

export interface NoticeDraft {
  company_id: string;
  company_name: string;
  to: string[];
  subject: string;
  body: string;
}

export interface LegalDocRow {
  kind: string;
  label: string;
  version: number;
  effective_at: string;
  material_change: boolean;
  summary: string | null;
  published_at: string;
  current: boolean;
  acceptances: number;
}

export interface LegalDocsView {
  documents: LegalDocRow[];
  kinds: Option[];
}

export interface LegalDocFull {
  kind: string;
  label: string;
  version: number;
  effective_at: string;
  content_md: string;
  material_change: boolean;
  summary: string | null;
  published_at: string;
}

export interface TaxIdClaimRow {
  id: number;
  tax_id: string;
  note: string;
  status: string;
  status_label: string;
  created_at: string;
  decided_at: string | null;
  claimant_email: string;
  holder: {
    company_id: string;
    name: string;
    created_at: string;
    subscription_status: string | null;
    subscription_status_label: string | null;
    paid: boolean;
  } | null;
  /** 還能釋出或駁回（後端判斷）。 */
  can_decide: boolean;
}

export interface TaxIdClaimsView {
  items: TaxIdClaimRow[];
  status_options: Option[];
  /** 畫面預設的篩選（後端給）。 */
  default_status: string;
}

/**
 * `<input type="datetime-local">` 的值一律當成臺北時間（與畫面上 `formatDateTime` 的顯示、後端通知信的
 * 「臺北時間」一致，不受瀏覽器所在時區影響；臺灣沒有日光節約時間）→ 帶 `+08:00` 的 ISO 字串。
 * 空值或格式不對時 null。
 */
export function taipeiInputToIso(value: string): string | null {
  const m = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(?::(\d{2}))?$/.exec(value);
  if (!m) return null;
  const iso = `${m[1]}T${m[2]}:${m[3] ?? "00"}+08:00`;
  return Number.isNaN(Date.parse(iso)) ? null : iso;
}

/** 把 JSON 存成檔案下載（事故紀錄匯出）。 */
export function downloadJson(data: unknown, filename: string): void {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}
