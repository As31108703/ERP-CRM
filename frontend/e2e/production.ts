import { spawnSync } from "node:child_process";
import { createHmac, randomUUID } from "node:crypto";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { inflateRawSync } from "node:zlib";
import { fileURLToPath } from "node:url";
import { expect, type APIRequestContext, type APIResponse, type Download, type Page } from "@playwright/test";
import { launchTargetProblem } from "./launchGuard";

/**
 * 正式模式端對端測試的共用工具：Mailpit 收信、帳號與公司的 API 準備步驟、統一編號產生。
 *
 * - 信件連結格式為 `<APP__PUBLIC_URL>/<路徑>#token=…`，取出路徑與片段後改用測試的 baseURL 開啟。
 * - 每次執行都用新的 email 與統一編號，重複執行不會撞到既有資料。
 * - 沒有工作階段的驗證路由（註冊、驗證、登入、以邀請建立帳號）每個 IP 每分鐘最多 30 次；
 *   測試全部從同一個 IP 送出，只有這種 429（`rate_limit`）依 Retry-After 等待後重試，
 *   不放寬正式環境的設定；其他 429 直接讓測試失敗。
 * - 信件以寄信前記下的既有信件 id 區分新舊（`mailSnapshot`），不比較時間。
 */

// 沒有預設值：正式模式的專案依賴 production-target，未設定時在任何寫入前就失敗
export const MAILPIT_URL = process.env.E2E_MAILPIT_URL ?? "";
export const PASSWORD = "e2e-測試密碼-長度足夠";

const RUN = `${Date.now().toString(36)}${Math.floor(Math.random() * 1296).toString(36)}`;
let serial = 0;

/** 這次執行專用的 email（Mailpit 收下所有信，網域不需要真的存在）。 */
export function uniqueEmail(tag: string): string {
  serial += 1;
  return `${tag}-${RUN}-${serial}@e2e.example.com`;
}

/** 這次執行專用的名稱後綴。 */
export function uniqueName(base: string): string {
  serial += 1;
  return `${base}${RUN.slice(-4)}${serial}`;
}

/** 依統一編號檢查碼規則產生合法的 8 碼（權數 1,2,1,2,1,2,4,1；總和可被 5 整除）。 */
export function validTaxId(): string {
  const weights = [1, 2, 1, 2, 1, 2, 4, 1];
  for (;;) {
    // 第 7 碼避開 7，不走「7 的特例」
    const digits = Array.from({ length: 7 }, (_, i) => (i === 6 ? [0, 1, 2, 3, 4, 5, 6, 8, 9][Math.floor(Math.random() * 9)] : Math.floor(Math.random() * 10)));
    for (let last = 0; last <= 9; last++) {
      const all = [...digits, last];
      const total = all.reduce((sum, d, i) => {
        const p = d * weights[i];
        return sum + Math.floor(p / 10) + (p % 10);
      }, 0);
      if (total % 5 === 0) return all.join("");
    }
  }
}

// ── Mailpit ─────────────────────────────────────────────────────────────

interface MailSummary {
  ID: string;
  To: { Address: string }[];
}

/** 寄給 `email` 的信（Mailpit search API，依收件人查詢）。 */
async function mailsTo(request: APIRequestContext, email: string): Promise<MailSummary[]> {
  const query = encodeURIComponent(`to:"${email}"`);
  const res = await request.get(`${MAILPIT_URL}/api/v1/search?query=${query}&limit=200`);
  expect(res.ok(), "Mailpit API 無法連線：請確認 docker compose 的 mailpit 服務已啟動").toBeTruthy();
  const list = (await res.json()) as { messages: MailSummary[] };
  const want = email.toLowerCase();
  return list.messages.filter((m) => m.To.some((t) => t.Address.toLowerCase() === want));
}

/**
 * 寄信「之前」先記下寄給 `email` 的既有信件 id；之後的 `mailLink`／`mailCount` 只認新增的信。
 * 不靠時鐘比較（測試機與容器的時間可能不同步）。
 */
export async function mailSnapshot(request: APIRequestContext, email: string): Promise<Set<string>> {
  return new Set((await mailsTo(request, email)).map((m) => m.ID));
}

/**
 * 等寄給 `email` 的新信中出現 `/<path>#token=` 連結，回傳「路徑＋片段」（不含網址開頭）。
 * `before`（`mailSnapshot` 的結果）中的信不算，避免拿到同一個人先前的連結。
 */
export async function mailLink(request: APIRequestContext, email: string, path: string, before: Set<string> = new Set()): Promise<string> {
  const pattern = new RegExp(`https?://[^\\s/]+(/${path}#token=[^\\s>"]+)`);
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    for (const m of await mailsTo(request, email)) {
      if (before.has(m.ID)) continue;
      const full = (await (await request.get(`${MAILPIT_URL}/api/v1/message/${m.ID}`)).json()) as { Text: string };
      const match = pattern.exec(full.Text);
      if (match) return match[1];
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  throw new Error(`30 秒內沒有收到寄給 ${email} 的 /${path} 連結`);
}

/** 寄給 `email` 的新信件數（`before` 之外；委任通知等不含連結的信）。 */
export async function mailCount(request: APIRequestContext, email: string, before: Set<string>): Promise<number> {
  return (await mailsTo(request, email)).filter((m) => !before.has(m.ID)).length;
}

// ── API 準備步驟 ─────────────────────────────────────────────────────────

export interface Account {
  email: string;
  name: string;
  password: string;
}

export interface Session {
  csrf: string;
  accountId: string;
  companies: { id: string; name: string }[];
  firms: { id: string; name: string }[];
}

/** 沒有工作階段、以每個 IP 每分鐘 30 次節流的驗證路由（後端 `throttle.hit_ip`）。 */
const IP_LIMITED = new Set([
  "/api/v1/auth/register",
  "/api/v1/auth/verify",
  "/api/v1/auth/login",
  "/api/v1/auth/password/forgot",
  "/api/v1/auth/password/reset",
  "/api/v1/company/invitations/signup",
]);

/**
 * 以某個瀏覽器 context 的 `request`（與頁面共用 cookie）呼叫正式模式 API。
 * 寫入一律帶 Origin；登入後的寫入另帶 csrf，公司範圍的寫入再帶 X-Company-Id 與冪等鍵。
 */
export class ProdApi {
  csrf = "";
  readonly request: APIRequestContext;
  readonly baseURL: string;

  constructor(request: APIRequestContext, baseURL: string) {
    this.request = request;
    this.baseURL = baseURL;
  }

  private get origin(): string {
    return new URL(this.baseURL).origin;
  }

  private url(path: string): string {
    return new URL(path, this.baseURL).toString();
  }

  /**
   * 送出寫入。只有沒有工作階段的驗證路由被「每個 IP 每分鐘」節流（429 `rate_limit`）時，
   * 依 Retry-After 等待後重試（最多 3 次）；其他 429（例如登入失敗太多次、邀請太多）照實回傳，
   * 讓測試直接失敗。
   */
  async send(
    method: "POST" | "PATCH" | "PUT" | "DELETE",
    path: string,
    body: unknown,
    opts: { company?: string; recordVersion?: number; idempotent?: boolean } = {},
  ): Promise<APIResponse> {
    const headers: Record<string, string> = { Origin: this.origin, "Content-Type": "application/json" };
    if (this.csrf) headers["x-csrf-token"] = this.csrf;
    if (opts.company) headers["X-Company-Id"] = opts.company;
    if (opts.company || opts.idempotent) headers["Idempotency-Key"] = randomUUID();
    if (opts.recordVersion !== undefined) headers["If-Match-Record"] = String(opts.recordVersion);
    for (let attempt = 0; ; attempt++) {
      const res = await this.request.fetch(this.url(path), { method, headers, data: body === undefined ? undefined : JSON.stringify(body) });
      if (res.status() !== 429 || attempt >= 3 || !IP_LIMITED.has(path)) return res;
      const code = ((await res.json().catch(() => null)) as { error?: { code?: string } } | null)?.error?.code;
      if (code !== "rate_limit") return res;
      const wait = Number(res.headers()["retry-after"] ?? "5");
      await new Promise((r) => setTimeout(r, (Math.min(Math.max(wait, 1), 70) + 1) * 1000));
    }
  }

  async get(path: string, company?: string): Promise<APIResponse> {
    return this.request.get(this.url(path), { headers: company ? { "X-Company-Id": company } : {} });
  }

  /** 送出並要求成功，回傳 JSON。 */
  async ok<T = Record<string, unknown>>(
    method: "POST" | "PATCH" | "PUT" | "DELETE",
    path: string,
    body: unknown,
    opts: { company?: string; recordVersion?: number; idempotent?: boolean } = {},
  ): Promise<T> {
    const res = await this.send(method, path, body, opts);
    expect(res.ok(), `${method} ${path} → ${res.status()} ${await res.text()}`).toBeTruthy();
    return (await res.json()) as T;
  }

  /** 重新讀取 `/auth/me`，更新 csrf。 */
  async me(): Promise<Session> {
    const res = await this.get("/api/v1/auth/me");
    expect(res.ok(), `GET /auth/me → ${res.status()}`).toBeTruthy();
    const me = (await res.json()) as {
      csrf: string;
      account: { id: string };
      companies: Session["companies"];
      firms: Session["firms"];
    };
    this.csrf = me.csrf;
    return { csrf: me.csrf, accountId: me.account.id, companies: me.companies, firms: me.firms };
  }

  async login(account: Account): Promise<Session> {
    this.csrf = "";
    await this.ok("POST", "/api/v1/auth/login", { email: account.email, password: account.password });
    return this.me();
  }
}

/** 以 API 註冊並點驗證信，回傳帳號（尚未登入）。 */
export async function registerVerified(api: ProdApi, tag: string, name: string): Promise<Account> {
  const account = { email: uniqueEmail(tag), name, password: PASSWORD };
  const before = await mailSnapshot(api.request, account.email);
  const res = await api.send("POST", "/api/v1/auth/register", {
    email: account.email,
    password: account.password,
    display_name: account.name,
    // 平台發布了服務條款與隱私權政策時（子專案 6），註冊要帶同意的版本
    ...(await legalAccept(api, ["terms", "privacy"], (docs) => ({ accept: docs }))),
  });
  expect(res.status(), `註冊 → ${await res.text()}`).toBe(202);
  const link = await mailLink(api.request, account.email, "verify", before);
  const token = new URL(link, api.baseURL).hash.replace(/^#token=/, "");
  await api.ok("POST", "/api/v1/auth/verify", { token });
  return account;
}

/**
 * 目前生效的條款版本（`GET /api/v1/legal`，公開）：有 `kinds` 中的文件時回傳 `body(版本)` 要加進
 * 請求的欄位，沒有時回傳空物件（平台還沒發布條款的環境照舊）。
 */
async function legalAccept(api: ProdApi, kinds: string[], body: (docs: Record<string, number>) => Record<string, unknown>): Promise<Record<string, unknown>> {
  const res = await api.get("/api/v1/legal");
  if (!res.ok()) return {};
  const { documents } = (await res.json()) as { documents: { kind: string; version: number }[] };
  const docs = Object.fromEntries(documents.filter((d) => kinds.includes(d.kind)).map((d) => [d.kind, d.version]));
  return Object.keys(docs).length ? body(docs) : {};
}

/** 已登入的帳號以 API 建立公司（產業範本預設零售），回傳公司 id（並切到這家公司）。 */
export async function createCompany(api: ProdApi, name: string, taxId = validTaxId(), industry: "retail" | "manufacturing" = "retail"): Promise<string> {
  const dpa = await legalAccept(api, ["dpa"], (docs) => ({ accept_dpa: docs.dpa }));
  const out = await api.ok<{ company: { id: string } }>("POST", "/api/v1/company", { name, tax_id: taxId, industry, ...dpa });
  await api.me();
  return out.company.id;
}

/** 以 API 邀請成員，被邀請的人以信中連結設定密碼並加入（`staffApi` 屬於被邀請者的瀏覽器 context）。 */
export async function inviteAndSignup(
  owner: ProdApi,
  company: string,
  staffApi: ProdApi,
  tag: string,
  name: string,
  roles: string[],
): Promise<Account> {
  const account = { email: uniqueEmail(tag), name, password: PASSWORD };
  const before = await mailSnapshot(owner.request, account.email);
  await owner.ok("POST", "/api/v1/company/members/invite", { email: account.email, roles }, { company });
  const link = await mailLink(owner.request, account.email, "accept-invite", before);
  const token = new URL(link, owner.baseURL).hash.replace(/^#token=/, "");
  await staffApi.ok("POST", "/api/v1/company/invitations/signup", { token, password: account.password, display_name: name });
  await acceptPendingLegal(staffApi);
  return account;
}

/**
 * 以邀請加入的帳號沒有在註冊時同意條款：已發布條款的環境裡，第一次登入會先看到同意畫面。
 * 這裡代替使用者同意 `/auth/me` 列出的待同意文件（沒有發布條款時是空的，什麼都不做）。
 */
export async function acceptPendingLegal(api: ProdApi): Promise<void> {
  await api.me();
  const res = await api.get("/api/v1/auth/me");
  expect(res.ok(), `GET /auth/me → ${res.status()}`).toBeTruthy();
  const pending = ((await res.json()) as { pending_legal?: { kind: string; version: number; company_id?: string }[] }).pending_legal ?? [];
  for (const doc of pending) {
    await api.ok("POST", "/api/v1/legal/accept", { kind: doc.kind, version: doc.version, ...(doc.company_id ? { company_id: doc.company_id } : {}) });
  }
}

/**
 * 畫面左右可以捲動的距離（px）：同時量整頁（`documentElement`）與主區 `#main`，取較大值。
 * 外殼的主區自己捲動（`overflow-y: auto` 讓 `overflow-x` 也變成 `auto`），內容太寬時是 `#main`
 * 左右捲動、整頁的寬度不變，只量整頁會漏掉。
 */
export async function horizontalOverflow(page: Page): Promise<number> {
  return page.evaluate(() => {
    const doc = document.documentElement;
    const main = document.getElementById("main");
    const pageOverflow = doc.scrollWidth - doc.clientWidth;
    const mainOverflow = main ? main.scrollWidth - main.clientWidth : 0;
    return Math.max(pageOverflow, mainOverflow);
  });
}

/** 以介面登入。 */
export async function uiLogin(page: Page, account: Account): Promise<void> {
  await page.goto("/#/login");
  await expect(page.getByTestId("page-login")).toBeVisible();
  await page.getByTestId("login-email").fill(account.email);
  await page.getByTestId("login-password").fill(account.password);
  await page.getByTestId("login-submit").click();
  await expect(page.getByTestId("page-login")).toHaveCount(0);
}

// ── 進銷存與零售（情境一）的 API 輔助 ─────────────────────────────────────

/** 讀取公司範圍的 API 並要求成功，回傳 JSON。 */
export async function apiGet<T = Record<string, unknown>>(api: ProdApi, path: string, company: string): Promise<T> {
  const res = await api.get(path, company);
  expect(res.ok(), `GET ${path} → ${res.status()} ${await res.text()}`).toBeTruthy();
  return (await res.json()) as T;
}

/** 以 API 新增一位客戶，回傳客戶 id。 */
export async function createCustomerId(api: ProdApi, company: string, name: string): Promise<string> {
  const out = await api.ok<{ result: string }>("POST", "/api/v1/crm/customers", { name }, { company });
  return out.result;
}

/** 台北時間的日期（`YYYY-MM-DD`），`offset` 是往後幾天。 */
export function taipeiDay(offset = 0): string {
  const now = new Date(Date.now() + offset * 86_400_000);
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit" }).format(now);
}

/** 公司某個倉庫中各商品的在庫數量（商品 id → 數量字串）。 */
export async function onHand(api: ProdApi, company: string, warehouseId: string): Promise<Record<string, string>> {
  const out = await apiGet<{ items: { item_id: string; on_hand: string }[] }>(api, `/api/v1/inventory/balances?limit=200&warehouse_id=${encodeURIComponent(warehouseId)}`, company);
  return Object.fromEntries(out.items.map((r) => [r.item_id, r.on_hand]));
}

/** 公司的倉庫（名稱 → id）。 */
export async function warehouseIds(api: ProdApi, company: string): Promise<Record<string, string>> {
  const out = await apiGet<{ items: { id: string; name: string }[] }>(api, "/api/v1/inventory/warehouses", company);
  return Object.fromEntries(out.items.map((w) => [w.name, w.id]));
}

/** 公司的商品（條碼 → id）。 */
export async function itemIdsByBarcode(api: ProdApi, company: string): Promise<Record<string, string>> {
  const out = await apiGet<{ items: { id: string; barcode: string | null }[] }>(api, "/api/v1/inventory/items?limit=200", company);
  return Object.fromEntries(out.items.filter((i) => i.barcode).map((i) => [i.barcode as string, i.id]));
}

// ── 製造（情境二）的 API 輔助 ─────────────────────────────────────────────

/** 以 API 新增一家供應商，回傳供應商 id。 */
export async function createSupplierId(api: ProdApi, company: string, name: string): Promise<string> {
  const out = await api.ok<{ result: string }>("POST", "/api/v1/purchasing/suppliers", { name, profile: {} }, { company });
  return out.result;
}

/** 公司的商品（編號 → id）。 */
export async function itemIdsByCode(api: ProdApi, company: string): Promise<Record<string, string>> {
  const out = await apiGet<{ items: { id: string; code: string }[] }>(api, "/api/v1/inventory/items?limit=200", company);
  return Object.fromEntries(out.items.map((i) => [i.code, i.id]));
}

export interface WorkOrderRow {
  id: string;
  doc_no: string;
  status: string;
  item_id: string;
  planned_qty: string;
  completed_qty: string;
  subcontract: boolean;
}

/** 公司的工單（新到舊）。 */
export async function workOrders(api: ProdApi, company: string): Promise<WorkOrderRow[]> {
  const out = await apiGet<{ items: WorkOrderRow[] }>(api, "/api/v1/manufacturing/work-orders?limit=200", company);
  return out.items;
}

/** 公司的發票請求（`status` 篩選，例如 `pending` 是待開立）。 */
export async function invoiceRequests(api: ProdApi, company: string, status?: string): Promise<{ source_kind: string; source_id: string; status: string }[]> {
  const q = status ? `?status=${encodeURIComponent(status)}` : "";
  const out = await apiGet<{ items: { source_kind: string; source_id: string; status: string }[] }>(api, `/api/v1/erp/invoice-requests${q}`, company);
  return out.items;
}

// ── 會計（子專案 3）的 API 輔助 ─────────────────────────────────────────────

/** `YYYY-MM` 往前或往後 `n` 個月。 */
export function addMonths(yyyymm: string, n: number): string {
  const [y, m] = yyyymm.split("-").map(Number);
  const index = y * 12 + (m - 1) + n;
  return `${Math.floor(index / 12)}-${String((index % 12) + 1).padStart(2, "0")}`;
}

/** `YYYY-MM` 的最後一天（`YYYY-MM-DD`）。 */
export function monthEnd(yyyymm: string): string {
  const [y, m] = yyyymm.split("-").map(Number);
  return `${yyyymm}-${String(new Date(Date.UTC(y, m, 0)).getUTCDate()).padStart(2, "0")}`;
}

/**
 * 台北時間今天之前、已經整段過完的最近一個雙月營業稅期（例如今天 2026-11-16 → 9–10 月），
 * 回傳兩個月份（`YYYY-MM`）。情境的開帳月是第一個月、業務都在第二個月，月結與 401 才能在今天做。
 */
export function lastVatPeriod(): { first: string; second: string } {
  const today = taipeiDay().slice(0, 7);
  const month = Number(today.slice(5, 7));
  // 本期的第一個月（1、3、5、7、9、11 月），再往前兩個月是上一期
  const current = addMonths(today, -((month - 1) % 2));
  const first = addMonths(current, -2);
  return { first, second: addMonths(first, 1) };
}

/** 改開帳日（`YYYY-MM-01`；要在還沒有過帳單據前）。 */
export async function setOpeningDate(api: ProdApi, company: string, day: string): Promise<void> {
  const settings = await apiGet<{ row_version: number }>(api, "/api/v1/erp/settings", company);
  await api.ok("PATCH", "/api/v1/erp/settings", { opening_date: day }, { company, recordVersion: settings.row_version });
}

export interface AccountRow {
  id: string;
  code: string;
  name: string;
  system_roles: string[];
}

/** 公司的科目表（含系統角色）。 */
export async function chartOfAccounts(api: ProdApi, company: string): Promise<AccountRow[]> {
  return (await apiGet<{ items: AccountRow[] }>(api, "/api/v1/accounting/accounts", company)).items;
}

/** 身上有系統角色 `role` 的科目 id（科目一律以角色找，不寫死代碼）。 */
export function accountByRole(chart: AccountRow[], role: string): string {
  const found = chart.filter((a) => a.system_roles.includes(role));
  expect(found.length, `找不到角色 ${role} 的科目`).toBe(1);
  return found[0].id;
}

export interface VoucherLineIn {
  account_id: string;
  debit: number;
  credit: number;
  party_kind?: "customer" | "supplier" | "channel";
  party_id?: string;
  channel_order_no?: string;
  memo?: string;
}

/** 新增並過帳一張手動傳票（`period` 例如 `202513` 是決算調整期），回傳傳票 id。 */
export async function postVoucher(api: ProdApi, company: string, body: { voucher_date: string; summary: string; lines: VoucherLineIn[]; period?: string }): Promise<string> {
  const out = await api.ok<{ result: string }>("POST", "/api/v1/accounting/vouchers", body, { company });
  await api.ok("POST", `/api/v1/accounting/vouchers/${out.result}/post`, {}, { company });
  return out.result;
}

/** 以 API 結算某月成本（`yyyymm`），已結算時略過。 */
export async function closeCost(api: ProdApi, company: string, yyyymm: string): Promise<void> {
  const res = await api.send("POST", `/api/v1/costing/periods/${yyyymm}/close`, { acknowledge_drafts: true }, { company });
  if (res.ok()) return;
  const code = ((await res.json().catch(() => null)) as { error?: { code?: string } } | null)?.error?.code;
  expect(code === "period_closed" || code === "already_closed", `成本結算 ${yyyymm} → ${res.status()} ${await res.text()}`).toBeTruthy();
}

/** 以 API 月結（鎖定）某月會計（`yyyymm`）。 */
export async function lockMonth(api: ProdApi, company: string, yyyymm: string): Promise<void> {
  // 成本結算等單據由 worker 入帳；月結第 1 步（單據與入帳）通過了才結帳
  await expect
    .poll(
      async () => {
        const month = await apiGet<{ steps: { key: string; status: string }[] }>(api, `/api/v1/accounting/closing/${yyyymm}`, company);
        return month.steps.find((s) => s.key === "documents")?.status;
      },
      { timeout: 30_000, message: `${yyyymm} 的單據與入帳` },
    )
    .toBe("done");
  await api.ok("POST", `/api/v1/accounting/closing/${yyyymm}/lock`, { acknowledge_drafts: true }, { company });
}

/**
 * 建立記帳事務所並和公司委任：事務所邀請公司老闆，老闆接受，負責人把自己指派為這家公司的記帳士。
 * `firmApi` 是事務所負責人（已登入）的 context。回傳事務所 id。
 */
export async function engageFirm(owner: ProdApi, company: string, ownerEmail: string, firmApi: ProdApi, firmName: string): Promise<string> {
  const created = await firmApi.ok<{ firm: { id: string } }>("POST", "/api/v1/firm", { name: firmName }, { idempotent: true });
  const firmId = created.firm.id;
  await firmApi.me();
  const invite = await firmApi.send("POST", `/api/v1/firm/${firmId}/engagements/invite`, { email: ownerEmail }, { idempotent: true });
  expect(invite.status(), `事務所邀請公司 → ${await invite.text()}`).toBe(202);
  const listed = await apiGet<{ engagements: { id: string; status: string; firm: { id: string } }[] }>(owner, "/api/v1/company/engagements", company);
  const pending = listed.engagements.filter((e) => e.status === "pending" && e.firm.id === firmId);
  expect(pending.length, `公司的待接受委任：${JSON.stringify(listed.engagements)}`).toBe(1);
  await owner.ok("POST", `/api/v1/company/engagements/${pending[0].id}/accept`, {}, { company });
  const me = await firmApi.me();
  await firmApi.ok("POST", `/api/v1/firm/${firmId}/engagements/${pending[0].id}/assign`, { account_ids: [me.accountId] }, {});
  return firmId;
}

/**
 * 把文字編成 Big5（CP950）位元組：以瀏覽器標準的 Big5 解碼表反查每個字元（只查檔案用到的字，
 * 不另外維護對照表）。ASCII 原樣輸出；表外的字直接讓測試失敗。
 */
export function encodeBig5(text: string): Buffer {
  const decoder = new TextDecoder("big5");
  const wanted = new Set([...text].filter((ch) => ch.charCodeAt(0) > 0x7f));
  const table = new Map<string, number[]>();
  for (let lead = 0x81; lead <= 0xfe && table.size < wanted.size; lead++) {
    for (const trail of [...Array.from({ length: 0x3f }, (_, i) => 0x40 + i), ...Array.from({ length: 0x5e }, (_, i) => 0xa1 + i)]) {
      const ch = decoder.decode(Uint8Array.from([lead, trail]));
      if (wanted.has(ch) && !table.has(ch)) table.set(ch, [lead, trail]);
    }
  }
  const bytes: number[] = [];
  for (const ch of text) {
    const code = ch.charCodeAt(0);
    if (code <= 0x7f) bytes.push(code);
    else {
      const pair = table.get(ch);
      if (!pair) throw new Error(`「${ch}」沒有 Big5 編碼`);
      bytes.push(...pair);
    }
  }
  return Buffer.from(bytes);
}

/** 網銀匯出的對帳單 CSV（Big5、CRLF）：`header` 是銀行自己的欄名，`rows` 每列照欄位順序。 */
export function bankStatementCsv(header: string[], rows: (string | number)[][]): Buffer {
  return encodeBig5([header, ...rows].map((r) => r.join(",")).join("\r\n") + "\r\n");
}

// ── 電子發票（子專案 4）的 API 輔助 ─────────────────────────────────────────

/**
 * 綠界測試替身（主機上啟動，或獨立的 `docker-compose.einvoice-e2e.yaml`）的網址，沒有預設值。
 * 替身的特店編號與金鑰是自編的假值（後端 `providers/ecpay/stub.py`），不是綠界的測試帳號。
 */
export const ECPAY_STUB_URL = process.env.E2E_ECPAY_STUB_URL?.trim() ?? "";
export const STUB_KEYS = { merchant_id: "STUB0001", hash_key: "STUBHASHKEY12345", hash_iv: "STUBHASHIV123456" };

/** 替身的網址只能是本機（切換模式是測試用的後門，不能指到別的地方）。 */
export function stubUrlProblem(): string | null {
  if (!ECPAY_STUB_URL) return "電子發票端對端需要 E2E_ECPAY_STUB_URL（綠界測試替身 ecpay-stub 的本機網址，見 README）";
  let host: string;
  try {
    host = new URL(ECPAY_STUB_URL).hostname;
  } catch {
    return "E2E_ECPAY_STUB_URL 不是正確的網址（例如 http://127.0.0.1:18290）";
  }
  return ["localhost", "127.0.0.1"].includes(host) ? null : "E2E_ECPAY_STUB_URL 只能指向本機的綠界測試替身";
}

/** 切換替身模式：`down` 模擬綠界連不上，`ok` 恢復。 */
export async function stubMode(request: APIRequestContext, mode: "ok" | "down"): Promise<void> {
  const res = await request.post(`${ECPAY_STUB_URL}/__stub/mode`, { data: { mode } });
  expect(res.ok(), `切換替身模式 ${mode} → ${res.status()}`).toBeTruthy();
  expect(((await res.json()) as { mode?: string }).mode).toBe(mode);
}

/** 以 API 填入替身的金鑰並測試連線（`test` 或 `live` 環境）。 */
export async function setStubKeys(api: ProdApi, company: string, environment: "test" | "live"): Promise<void> {
  await api.ok("PUT", `/api/v1/einvoice/credentials/${environment}`, STUB_KEYS, { company });
  await api.ok("POST", "/api/v1/einvoice/settings/test-connection", { environment }, { company });
}

/**
 * 以 SP3 的撥款資料 API 產生蝦皮上個月的月結請求：寫入一份只有「代收金額」（由系統開立）的
 * 月結對帳單並確認入帳，子專案 3 建立通路結算單據與開給平台的彙總發票請求，子專案 4 建立草稿。
 */
export async function shopeeMonthlySettlement(api: ProdApi, company: string, channel: string, amount: number): Promise<void> {
  const month = addMonths(taipeiDay().slice(0, 7), -1);
  const statement = await api.ok<{ result: string }>(
    "POST",
    "/api/v1/accounting/payouts/statements",
    {
      channel_account_id: channel,
      kind: "monthly_settlement",
      statement_key: uniqueName("SHOPEE-"),
      period_from: `${month}-01`,
      period_to: monthEnd(month),
      net_amount: 0,
      lines: [],
      invoice_split: [{ label: "代收金額", amount, issue_via: "system" }],
    },
    { company },
  );
  await api.ok("POST", `/api/v1/accounting/payouts/${statement.result}/confirm`, {}, { company });
}

/** 以 API 下一張含稅訂單並確認，回傳訂單 id；`fields` 是載具、捐贈碼、買方統編等表頭欄位。 */
export async function confirmedOrder(
  api: ProdApi,
  company: string,
  lines: { item_id: string; qty: string; unit_price_minor: number }[],
  fields: Record<string, unknown>,
): Promise<string> {
  const order = await api.ok<{ result: string }>("POST", "/api/v1/sales/sales-orders", { lines, price_includes_tax: true, ...fields }, { company });
  const doc = await apiGet<{ row_version: number }>(api, `/api/v1/sales/sales-orders/${order.result}`, company);
  await api.ok("POST", `/api/v1/sales/sales-orders/${order.result}/confirm`, {}, { company, recordVersion: doc.row_version });
  return order.result;
}

/** 以 API 由訂單轉出貨並過帳，回傳出貨單（id、單號）。 */
export async function shipOrder(api: ProdApi, company: string, order: string): Promise<{ id: string; docNo: string }> {
  const created = await api.ok<{ result: string }>("POST", "/api/v1/sales/shipments", { source_kind: "sal_order", source_id: order }, { company });
  const doc = await apiGet<{ row_version: number }>(api, `/api/v1/sales/shipments/${created.result}`, company);
  await api.ok("POST", `/api/v1/sales/shipments/${created.result}/post`, {}, { company, recordVersion: doc.row_version });
  const posted = await apiGet<{ doc_no: string }>(api, `/api/v1/sales/shipments/${created.result}`, company);
  return { id: created.result, docNo: posted.doc_no };
}

/** 以 API 過帳一張退回入庫的銷貨退回單（出貨單第一列退 `qty`），回傳退回單 id。 */
export async function returnShipment(api: ProdApi, company: string, shipment: string, qty: string): Promise<string> {
  const base = "/api/v1/sales/returns";
  const created = await api.ok<{ result: string }>("POST", base, { source_kind: "sal_shipment", source_id: shipment, shipment_id: shipment }, { company });
  const doc = await apiGet<{ row_version: number; lines: { item_id: string | null; shipment_line_id: string }[] }>(api, `${base}/${created.result}`, company);
  const [line] = doc.lines.filter((l) => l.item_id);
  await api.ok("PATCH", `${base}/${created.result}`, { lines: [{ shipment_line_id: line.shipment_line_id, qty }] }, { company, recordVersion: doc.row_version });
  const updated = await apiGet<{ row_version: number }>(api, `${base}/${created.result}`, company);
  await api.ok("POST", `${base}/${created.result}/post`, {}, { company, recordVersion: updated.row_version });
  return created.result;
}

/** 一張來源單據的發票狀態（`GET /einvoice/by-source`）。 */
export async function invoicesOf(api: ProdApi, company: string, sourceKind: string, sourceId: string): Promise<{ invoice_id: string | null; number: string | null; status: string }[]> {
  const out = await apiGet<{ items: { invoice_id: string | null; number: string | null; status: string }[] }>(
    api,
    `/api/v1/einvoice/by-source?source_kind=${encodeURIComponent(sourceKind)}&source_id=${encodeURIComponent(sourceId)}`,
    company,
  );
  return out.items;
}

// ── 子專案 5：通路、物流與開放 API 的替身與輔助 ──────────────────────────────

/**
 * 官網測試替身（後端 `developer/website_stub.py`）與綠界物流測試替身的網址，沒有預設值、只能是本機。
 * 兩者都在主機上啟動，或以獨立的 `docker-compose.channels-e2e.yaml`（自己的 compose project）啟動。
 */
export const WEBSITE_STUB_URL = process.env.E2E_WEBSITE_STUB_URL?.trim() ?? "";
export const LOGISTICS_STUB_URL = process.env.E2E_ECPAY_LOGISTICS_STUB_URL?.trim() ?? "";
/**
 * 綠界物流替身在容器裡、ERP 後端在主機上時，替身送貨態通知要改連的 `scheme://主機:埠`
 * （例如 `http://host.docker.internal:18381`）；替身也在主機上時不用設定。
 */
export const HOOK_ORIGIN = process.env.E2E_HOOK_ORIGIN?.trim() ?? "";
/** 綠界物流替身的特店編號與金鑰：自編的假值（後端 `providers/ecpay/stub.py`），不是綠界的測試帳號。 */
export const LOGISTICS_STUB_KEYS = { merchant_id: "STUB0002", hash_key: "STUBLOGKEY123456", hash_iv: "STUBLOGIV1234567" };

/** 本機平常使用的 docker compose 環境的埠（18080、18081）：測試替身不能指到這裡（README「測試」）。 */
const RESERVED_PORTS = new Set(["18080", "18081"]);

function localUrlProblem(name: string, value: string): string | null {
  if (!value) return `需要 ${name}（測試替身的本機網址，見 README「測試」）`;
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    return `${name} 不是正確的網址（例如 http://127.0.0.1:18291）`;
  }
  if (!["localhost", "127.0.0.1"].includes(url.hostname)) return `${name} 只能指向本機的測試替身`;
  if (RESERVED_PORTS.has(url.port)) return `${name} 指到本機開發環境的埠，請改用測試替身自己的埠（例如 18291）`;
  return null;
}

/** 正式模式通路情境需要兩個替身；回傳第一個問題（都沒問題時 null）。 */
export function channelStubProblem(): string | null {
  return localUrlProblem("E2E_WEBSITE_STUB_URL", WEBSITE_STUB_URL) ?? localUrlProblem("E2E_ECPAY_LOGISTICS_STUB_URL", LOGISTICS_STUB_URL);
}

/** 沙盒情境只需要官網替身。 */
export function websiteStubProblem(): string | null {
  return localUrlProblem("E2E_WEBSITE_STUB_URL", WEBSITE_STUB_URL);
}

/** 這個情境在官網替身上用的路徑（每個情境各自一條，收到的事件不會混在一起）。 */
export function stubHookPath(tag: string): string {
  return `/hooks/${uniqueName(tag).replace(/[^A-Za-z0-9_-]/g, "")}-${randomUUID().slice(0, 8)}`;
}

/** 把 webhook 密鑰（只在建立時顯示一次）交給官網替身，替身以它驗簽章。 */
export async function websiteStubSecret(request: APIRequestContext, path: string, secret: string): Promise<void> {
  const res = await request.post(`${WEBSITE_STUB_URL}/__stub/secret`, { data: { path, secret } });
  expect(res.ok(), `設定官網替身的密鑰 → ${res.status()}`).toBeTruthy();
  expect(((await res.json()) as { path?: string }).path).toBe(path);
}

export interface StubEvent {
  path: string;
  event_id: string | null;
  type: string | null;
  verified: boolean;
  data: { order?: { external_order_id?: string; status?: string; version?: number }; shipment?: { tracking_number?: string | null; carrier?: string } } | null;
}

/** 官網替身在某條路徑收到的事件（依收到的順序）。 */
export async function websiteReceived(request: APIRequestContext, path: string): Promise<StubEvent[]> {
  const res = await request.get(`${WEBSITE_STUB_URL}/received?path=${encodeURIComponent(path)}`);
  expect(res.ok(), `讀官網替身 → ${res.status()}`).toBeTruthy();
  return (await res.json()) as StubEvent[];
}

/** 等官網替身收到驗過簽章的 `type` 事件（webhook 在背景送出），回傳那一則。 */
export async function expectStubEvent(request: APIRequestContext, path: string, type: string, match: (e: StubEvent) => boolean = () => true): Promise<StubEvent> {
  let found: StubEvent | undefined;
  await expect
    .poll(
      async () => {
        found = (await websiteReceived(request, path)).find((e) => e.type === type && e.verified && match(e));
        return Boolean(found);
      },
      { timeout: 90_000, message: `官網替身沒有收到驗過簽章的 ${type}` },
    )
    .toBe(true);
  return found as StubEvent;
}

/**
 * 綠界物流替身送出有正確檢查碼的貨態通知（`code` 是綠界的貨態代碼，例如 2067「已取貨」）。
 * 通知網址用建單時帶來的 `ServerReplyURL`；`HOOK_ORIGIN` 有設定時換掉主機與埠。
 */
export async function logisticsNotify(request: APIRequestContext, code: string, merchantTradeNo?: string): Promise<void> {
  const data: Record<string, string> = { code };
  if (merchantTradeNo) data.merchant_trade_no = merchantTradeNo;
  if (HOOK_ORIGIN) data.origin = HOOK_ORIGIN;
  const res = await request.post(`${LOGISTICS_STUB_URL}/_stub/notify`, { data });
  // 參數不對時替身回 422、送不出時回 502，`detail` 是原因
  expect(res.ok(), `替身送貨態 → ${res.status()} ${res.ok() ? "" : await res.text()}`).toBeTruthy();
  const out = (await res.json()) as { status?: number; body?: string };
  expect(out.status, `ERP 回應貨態通知 ${out.status} ${out.body}`).toBe(200);
  expect(out.body).toBe("1|OK");
}

/** 以子專案 2 的 API 建立通路帳號，回傳 id。 */
export async function createChannelAccount(api: ProdApi, company: string, kind: string, name: string, shopId?: string): Promise<string> {
  const body: Record<string, string> = { kind, display_name: name };
  if (shopId) body.external_shop_id = shopId;
  return (await api.ok<{ result: string }>("POST", "/api/v1/sales/channel-accounts", body, { company })).result;
}

export interface ChannelOrderRow {
  id: string;
  external_order_id: string;
  status: string;
  status_label: string;
  attention: string | null;
  sales_order: { id: string; doc_no: string } | null;
}

/** 平台訂單（以平台訂單編號查；`q` 省略時列出全部，最多 200 張）。 */
export async function channelOrders(api: ProdApi, company: string, q?: string): Promise<ChannelOrderRow[]> {
  const query = q ? `&q=${encodeURIComponent(q)}` : "";
  return (await apiGet<{ items: ChannelOrderRow[] }>(api, `/api/v1/channels/orders?limit=200${query}`, company)).items;
}

/** 測試用的平台報表與撥款檔（與後端黃金測試同一份，`backend/tests/fixtures/channels`；個資都是假資料）。 */
export function channelFixture(name: string): { name: string; mimeType: string; buffer: Buffer } {
  const path = fileURLToPath(new URL(`../../backend/tests/fixtures/channels/${name}`, import.meta.url));
  const mimeType = name.endsWith(".csv") ? "text/csv" : "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
  return { name, mimeType, buffer: readFileSync(path) };
}

/** 一張官網訂單（開放 API 的本文）；`fulfillment` 與 `recipient` 依取貨方式給。 */
export function websiteOrderBody(externalOrderId: string, code: string, kind: "seller_home" | "seller_cvs"): Record<string, unknown> {
  const recipient =
    kind === "seller_cvs"
      ? { name: "陳收件", phone: "0922333444", cvs: { brand: "7-11", store_id: "131386", store_name: "測試門市" } }
      : { name: "陳收件", phone: "0922333444", address: "臺北市中正區測試路 1 號" };
  return {
    external_order_id: externalOrderId,
    placed_at: new Date().toISOString(),
    payment: { status: "paid", paid_at: new Date().toISOString(), method_note: "信用卡" },
    recipient,
    fulfillment: { kind },
    lines: [{ code, quantity: 1, unit_price_cents: 15000 }],
    amounts: { items_total: 150, shipping_fee_buyer: 60, order_total: 210 },
  };
}

/** 以開放 API 金鑰呼叫（沒有 cookie；寫入帶新的 Idempotency-Key）。 */
export async function openApi(request: APIRequestContext, baseURL: string, key: string, method: "GET" | "POST", path: string, body?: unknown): Promise<APIResponse> {
  const headers: Record<string, string> = { Authorization: `Bearer ${key}` };
  if (method === "POST") {
    headers["Idempotency-Key"] = randomUUID();
    headers["Content-Type"] = "application/json";
  }
  return request.fetch(new URL(`/api/open/v1${path}`, baseURL).toString(), { method, headers, data: body === undefined ? undefined : JSON.stringify(body) });
}

// ── 子專案 6：命令列、測試輔助、平台管理後台、Mailpit 帳單信、壓縮檔 ─────────────────────────

/**
 * 專用 e2e 環境（`scripts/e2e_launch.sh`）提供的三個值，沒有預設值：
 * - `E2E_PROD_CLI`：以 e2e 後端的設定執行 `python -m src.cli` 的命令開頭（例如
 *   `scripts/e2e_launch.sh cli prod`），用來建立第一位平台管理員與 `jobs run-once`；
 * - `E2E_PROD_TOOL`：測試輔助 `python -m tests.launch.e2e_tool` 的命令開頭（把試用到期日改為昨天）；
 * - `E2E_PLATFORM_BASE_URL`：平台管理後台的網址（和一般使用者的網域不同，例如
 *   `http://127.0.0.1:18382`）。
 */
export const PROD_CLI = process.env.E2E_PROD_CLI?.trim() ?? "";
export const PROD_TOOL = process.env.E2E_PROD_TOOL?.trim() ?? "";
export const PLATFORM_BASE_URL = process.env.E2E_PLATFORM_BASE_URL?.trim().replace(/\/+$/, "") ?? "";

/** 子專案 6 的情境需要的環境變數沒設定或指向平常使用的環境時，回傳略過的原因（檢查在 launchGuard.ts）。 */
export function launchEnvProblem(): string | null {
  return launchTargetProblem(process.env);
}

function runPrefix(prefix: string, args: string[], input?: string): string {
  // 命令開頭由 e2e 環境給（已加上 shell 引號），參數照原樣傳入
  const res = spawnSync("bash", ["-c", `${prefix} "$@"`, "e2e", ...args], { input, encoding: "utf-8", timeout: 180_000 });
  if (res.status !== 0) throw new Error(`${prefix} ${args.join(" ")} 結束碼 ${String(res.status)}：${res.stderr.slice(-2000)}`);
  return res.stdout;
}

/** 以 e2e 後端的設定執行命令列工具，回傳標準輸出。 */
export function prodCli(args: string[], input?: string): string {
  return runPrefix(PROD_CLI, args, input);
}

/** 測試輔助（`tests/launch/e2e_tool.py`）。 */
export function prodTool(args: string[]): string {
  return runPrefix(PROD_TOOL, args);
}

/** `jobs run-once --kind <kind>`，回傳執行的筆數（背景工作程序也在跑，可能已經先執行了）。 */
export function runJobOnce(kind: string): number {
  const out = prodCli(["jobs", "run-once", "--kind", kind]);
  const m = /執行了 (\d+) 筆背景工作/.exec(out);
  return m ? Number(m[1]) : 0;
}

/** RFC 6238 的 6 位數驗證碼（SHA-1、30 秒）。 */
export function totpCode(secret: string, step: number): string {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  let bits = "";
  for (const c of secret.replace(/=+$/, "").toUpperCase()) {
    const v = alphabet.indexOf(c);
    if (v < 0) throw new Error("驗證器金鑰不是 base32");
    bits += v.toString(2).padStart(5, "0");
  }
  const key = Buffer.from((bits.match(/.{8}/g) ?? []).map((b) => Number.parseInt(b, 2)));
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(step));
  const mac = createHmac("sha1", key).update(counter).digest();
  const offset = mac[mac.length - 1] & 0x0f;
  const value = (mac.readUInt32BE(offset) & 0x7fffffff) % 1_000_000;
  return String(value).padStart(6, "0");
}

export interface PlatformAdmin {
  email: string;
  name: string;
  password: string;
  secret: string;
  /** 已用過的最後一個時間步（後端拒絕重複使用同一個驗證碼）。 */
  lastStep: number;
}

let admin: PlatformAdmin | null = null;

function adminCachePath(): string {
  const dir = process.env.E2E_LAUNCH_DIR?.trim() || join(tmpdir(), "erpcrm-launch-e2e");
  mkdirSync(dir, { recursive: true });
  return join(dir, "platform-admin.json");
}

/**
 * 第一位平台管理員：由命令列建立（`platform-operator create`，密碼從標準輸入），從印出的
 * otpauth 網址取出驗證器金鑰。同一個資料庫已經有管理員時（同一套環境第二次執行）沿用上次記下的
 * 帳號（狀態目錄的 platform-admin.json）。
 */
export function platformAdmin(): PlatformAdmin {
  if (admin) return admin;
  const cache = adminCachePath();
  const fresh: PlatformAdmin = { email: uniqueEmail("platform-admin"), name: "平台管理員", password: PASSWORD, secret: "", lastStep: 0 };
  try {
    const out = prodCli(["platform-operator", "create", "--email", fresh.email, "--name", fresh.name], `${fresh.password}\n`);
    const uri = /otpauth:\/\/\S+/.exec(out)?.[0];
    if (!uri) throw new Error("命令列沒有印出兩步驟驗證網址");
    fresh.secret = new URL(uri).searchParams.get("secret") ?? "";
    admin = fresh;
  } catch (err) {
    if (!String(err).includes("admin_exists")) throw err;
    admin = JSON.parse(readFileSync(cache, "utf-8")) as PlatformAdmin;
  }
  writeFileSync(cache, JSON.stringify(admin), { mode: 0o600 });
  return admin;
}

/** 下一個還沒用過的驗證碼（同一個 30 秒內已經用過時等到下一個時間步）。 */
export async function nextTotp(): Promise<string> {
  const a = platformAdmin();
  for (;;) {
    const step = Math.floor(Date.now() / 30_000);
    if (step > a.lastStep) {
      a.lastStep = step;
      writeFileSync(adminCachePath(), JSON.stringify(a), { mode: 0o600 });
      return totpCode(a.secret, step);
    }
    await new Promise((r) => setTimeout(r, (step + 1) * 30_000 - Date.now() + 200));
  }
}

/** 在平台管理後台的網域登入（email、密碼與驗證碼一起送出）；登入後 5 分鐘內的敏感操作不必再驗證。 */
export async function platformLogin(page: Page): Promise<void> {
  const a = platformAdmin();
  await page.goto(`${PLATFORM_BASE_URL}/platform/login`);
  await expect(page.getByTestId("platform-login")).toBeVisible();
  await page.getByTestId("platform-login-email").fill(a.email);
  await page.getByTestId("platform-login-password").fill(a.password);
  await page.getByTestId("platform-login-totp").fill(await nextTotp());
  await page.getByTestId("platform-login-submit").click();
  await expect(page.getByTestId("platform-login")).toHaveCount(0);
}

/** 以平台後台頁面的工作階段（同一個 context 的 cookie）送出平台 API 的寫入。 */
export async function platformWrite<T = Record<string, unknown>>(page: Page, method: "POST" | "PATCH", path: string, body: unknown): Promise<T> {
  const me = await page.request.get(`${PLATFORM_BASE_URL}/api/v1/platform/me`);
  expect(me.ok(), `GET /platform/me → ${me.status()}`).toBeTruthy();
  const { csrf } = (await me.json()) as { csrf: string };
  const res = await page.request.fetch(`${PLATFORM_BASE_URL}${path}`, {
    method,
    headers: { Origin: PLATFORM_BASE_URL, "Content-Type": "application/json", "X-CSRF-Token": csrf, "Idempotency-Key": randomUUID() },
    data: JSON.stringify(body),
  });
  expect(res.ok(), `${method} ${path} → ${res.status()} ${await res.text()}`).toBeTruthy();
  return (await res.json()) as T;
}

/** 寄給 `email` 的新信中，主旨含 `subject` 的那一封的內文（等最多 30 秒）。 */
export async function mailText(request: APIRequestContext, email: string, subject: RegExp, before: Set<string>): Promise<string> {
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    for (const m of await mailsTo(request, email)) {
      if (before.has(m.ID)) continue;
      const full = (await (await request.get(`${MAILPIT_URL}/api/v1/message/${m.ID}`)).json()) as { Subject: string; Text: string };
      if (subject.test(full.Subject)) return full.Text;
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  throw new Error(`30 秒內沒有收到寄給 ${email}、主旨符合 ${String(subject)} 的信`);
}

/**
 * 讀 zip（下載的範本、匯出包、診斷包）：依中央目錄列出每個檔案並解開（只支援不壓縮與 deflate，
 * 這些檔案都是 Python zipfile／openpyxl 產生的）。
 */
export function unzip(buf: Buffer): Map<string, Buffer> {
  let eocd = -1;
  for (let i = buf.length - 22; i >= Math.max(0, buf.length - 65_557); i--) {
    if (buf.readUInt32LE(i) === 0x06054b50) {
      eocd = i;
      break;
    }
  }
  if (eocd < 0) throw new Error("不是 zip 檔");
  const count = buf.readUInt16LE(eocd + 10);
  let p = buf.readUInt32LE(eocd + 16);
  const out = new Map<string, Buffer>();
  for (let n = 0; n < count; n++) {
    if (buf.readUInt32LE(p) !== 0x02014b50) throw new Error("zip 中央目錄格式不符");
    const method = buf.readUInt16LE(p + 10);
    const size = buf.readUInt32LE(p + 20);
    const nameLen = buf.readUInt16LE(p + 28);
    const extraLen = buf.readUInt16LE(p + 30);
    const commentLen = buf.readUInt16LE(p + 32);
    const local = buf.readUInt32LE(p + 42);
    const name = buf.subarray(p + 46, p + 46 + nameLen).toString("utf-8");
    const start = local + 30 + buf.readUInt16LE(local + 26) + buf.readUInt16LE(local + 28);
    const raw = buf.subarray(start, start + size);
    out.set(name, method === 8 ? inflateRawSync(raw) : Buffer.from(raw));
    p += 46 + nameLen + extraLen + commentLen;
  }
  return out;
}

/** 下載的檔案內容。 */
export async function downloaded(download: Download): Promise<Buffer> {
  const path = await download.path();
  if (!path) throw new Error(`下載失敗：${String(await download.failure())}`);
  return readFileSync(path);
}

/** xlsx 的工作表名稱（依活頁簿順序）與隱藏的工作表。 */
export function xlsxSheets(buf: Buffer): { names: string[]; hidden: string[] } {
  const xml = unzip(buf).get("xl/workbook.xml")?.toString("utf-8") ?? "";
  const sheets = [...xml.matchAll(/<sheet\b([^>]*)\/?>/g)].map((m) => m[1]);
  const attr = (s: string, a: string): string => new RegExp(`${a}="([^"]*)"`).exec(s)?.[1] ?? "";
  return { names: sheets.map((s) => attr(s, "name")), hidden: sheets.filter((s) => attr(s, "state") === "hidden").map((s) => attr(s, "name")) };
}
