import { randomUUID } from "node:crypto";
import { expect, type APIRequestContext, type APIResponse, type Page } from "@playwright/test";

/**
 * 正式模式端對端測試的共用工具：Mailpit 收信、帳號與公司的 API 準備步驟、統一編號產生。
 *
 * - 信件連結格式為 `<APP__PUBLIC_URL>/<路徑>#token=…`，取出路徑與片段後改用測試的 baseURL 開啟。
 * - 每次執行都用新的 email 與統一編號，重複執行不會撞到既有資料。
 * - 沒有工作階段的驗證路由（註冊、驗證、登入、以邀請建立帳號）每個 IP 每分鐘最多 30 次；
 *   測試全部從同一個 IP 送出，遇到 429 時依 Retry-After 等待後重試，不放寬正式環境的設定。
 */

export const MAILPIT_URL = process.env.E2E_MAILPIT_URL ?? "http://localhost:8025";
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
  Created: string;
}

/**
 * 等寄給 `email` 的信中出現 `/<path>#token=` 連結，回傳「路徑＋片段」（不含網址開頭）。
 * `after` 之後收到的信才算，避免拿到同一個人先前的連結。
 */
export async function mailLink(request: APIRequestContext, email: string, path: string, after = 0): Promise<string> {
  const pattern = new RegExp(`https?://[^\\s/]+(/${path}#token=[^\\s>"]+)`);
  const deadline = Date.now() + 30_000;
  const want = email.toLowerCase();
  while (Date.now() < deadline) {
    const res = await request.get(`${MAILPIT_URL}/api/v1/messages?limit=200`);
    expect(res.ok(), "Mailpit API 無法連線：請確認 docker compose 的 mailpit 服務已啟動").toBeTruthy();
    const list = (await res.json()) as { messages: MailSummary[] };
    const mine = list.messages.filter(
      (m) => m.To.some((t) => t.Address.toLowerCase() === want) && Date.parse(m.Created) >= after,
    );
    for (const m of mine) {
      const full = (await (await request.get(`${MAILPIT_URL}/api/v1/message/${m.ID}`)).json()) as { Text: string };
      const match = pattern.exec(full.Text);
      if (match) return match[1];
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  throw new Error(`30 秒內沒有收到寄給 ${email} 的 /${path} 連結`);
}

/** 寄給 `email`、`after` 之後收到的信件數（委任通知等不含連結的信）。 */
export async function mailCount(request: APIRequestContext, email: string, after: number): Promise<number> {
  const res = await request.get(`${MAILPIT_URL}/api/v1/messages?limit=200`);
  const list = (await res.json()) as { messages: MailSummary[] };
  const want = email.toLowerCase();
  return list.messages.filter((m) => m.To.some((t) => t.Address.toLowerCase() === want) && Date.parse(m.Created) >= after).length;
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

  /** 送出寫入；遇到 429 依 Retry-After 等待後重試（最多 3 次）。 */
  async send(
    method: "POST" | "PATCH" | "DELETE",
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
      if (res.status() !== 429 || attempt >= 3) return res;
      const wait = Number(res.headers()["retry-after"] ?? "5");
      await new Promise((r) => setTimeout(r, (Math.min(Math.max(wait, 1), 70) + 1) * 1000));
    }
  }

  async get(path: string, company?: string): Promise<APIResponse> {
    return this.request.get(this.url(path), { headers: company ? { "X-Company-Id": company } : {} });
  }

  /** 送出並要求成功，回傳 JSON。 */
  async ok<T = Record<string, unknown>>(
    method: "POST" | "PATCH" | "DELETE",
    path: string,
    body: unknown,
    opts: { company?: string; recordVersion?: number } = {},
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
  const res = await api.send("POST", "/api/v1/auth/register", {
    email: account.email,
    password: account.password,
    display_name: account.name,
  });
  expect(res.status(), `註冊 → ${await res.text()}`).toBe(202);
  const link = await mailLink(api.request, account.email, "verify");
  const token = new URL(link, api.baseURL).hash.replace(/^#token=/, "");
  await api.ok("POST", "/api/v1/auth/verify", { token });
  return account;
}

/** 已登入的帳號以 API 建立公司，回傳公司 id（並切到這家公司）。 */
export async function createCompany(api: ProdApi, name: string, taxId = validTaxId()): Promise<string> {
  const out = await api.ok<{ company: { id: string } }>("POST", "/api/v1/company", { name, tax_id: taxId, industry: "retail" });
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
  const since = Date.now() - 1000;
  await owner.ok("POST", "/api/v1/company/members/invite", { email: account.email, roles }, { company });
  const link = await mailLink(owner.request, account.email, "accept-invite", since);
  const token = new URL(link, owner.baseURL).hash.replace(/^#token=/, "");
  await staffApi.ok("POST", "/api/v1/company/invitations/signup", { token, password: account.password, display_name: name });
  await staffApi.me();
  return account;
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
