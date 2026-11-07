import { expect, test, type Browser, type BrowserContext, type Page } from "@playwright/test";
import {
  createCompany,
  inviteAndSignup,
  mailLink,
  mailSnapshot,
  PASSWORD,
  ProdApi,
  registerVerified,
  uiLogin,
  uniqueEmail,
  uniqueName,
  validTaxId,
} from "./production";

/**
 * 正式模式（雲端版）的端對端測試：對 `docker-compose.production.yaml` 起來的
 * frontend-prod（預設 http://localhost:18081，以 E2E_PROD_BASE_URL 指定）與 Mailpit 執行。
 * 每個測試都用新的 email、公司名稱與統一編號，可以重複執行。
 */

interface Actor {
  context: BrowserContext;
  page: Page;
  api: ProdApi;
}

async function actor(browser: Browser, baseURL: string, options: Parameters<Browser["newContext"]>[0] = {}): Promise<Actor> {
  const context = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei", ...options });
  const page = await context.newPage();
  return { context, page, api: new ProdApi(context.request, baseURL) };
}

/** 註冊、驗證並以 API 登入（不經過介面，節省時間）。 */
async function signedIn(browser: Browser, baseURL: string, tag: string, name: string) {
  const a = await actor(browser, baseURL);
  const account = await registerVerified(a.api, tag, name);
  const session = await a.api.login(account);
  return { ...a, account, session };
}

/** 以 API 新增一位客戶。 */
async function createCustomer(api: ProdApi, company: string, name: string): Promise<void> {
  await api.ok("POST", "/api/v1/crm/customers", { name }, { company });
}

interface World {
  ownerA: Awaited<ReturnType<typeof signedIn>>;
  companyA: string;
  companyAName: string;
  ownerB: Awaited<ReturnType<typeof signedIn>>;
  companyB: string;
  companyBName: string;
  firmOwner: Awaited<ReturnType<typeof signedIn>>;
  staff: Awaited<ReturnType<typeof signedIn>>;
}

let shared: Promise<World> | null = null;

/**
 * 後五個測試共用的帳號：兩家公司的老闆、事務所負責人與同仁。
 * 註冊、驗證、登入都算在每個 IP 每分鐘 30 次的上限內，共用帳號讓一次執行遠低於上限。
 * 各測試仍自行建立它要檢查的資料（事務所、委任、客戶），不依賴其他測試先跑。
 * 測試失敗時 Playwright 會換新的 worker，這份共用資料會重新建立。
 */
function world(browser: Browser, baseURL: string): Promise<World> {
  shared ??= (async () => {
    const ownerA = await signedIn(browser, baseURL, "owner-a", "甲公司老闆");
    const companyAName = uniqueName("甲記商行");
    const companyA = await createCompany(ownerA.api, companyAName);
    const ownerB = await signedIn(browser, baseURL, "owner-b", "乙公司老闆");
    const companyBName = uniqueName("乙記工坊");
    const companyB = await createCompany(ownerB.api, companyBName);
    const firmOwner = await signedIn(browser, baseURL, "firm-owner", "張記帳士");
    const staff = await signedIn(browser, baseURL, "firm-staff", "吳助理");
    return { ownerA, companyA, companyAName, ownerB, companyB, companyBName, firmOwner, staff };
  })();
  return shared;
}

async function openCrm(page: Page, customer: string) {
  await page.goto("/#/m/crm");
  await expect(page.getByTestId("page-crm-production")).toBeVisible();
  const row = page.getByTestId("crm-row").filter({ hasText: customer });
  await expect(row).toBeVisible();
  return row;
}

test.describe("production", () => {
  test.describe.configure({ timeout: 240_000 });

  test("register verify create company invite accept", async ({ browser, baseURL }) => {
    const owner = await actor(browser, baseURL!);
    const page = owner.page;
    const email = uniqueEmail("owner");
    const company = uniqueName("晨光商行");

    // 註冊（介面）→ 驗證信 → 驗證完成
    const verifyBefore = await mailSnapshot(owner.api.request, email);
    await page.goto("/#/register");
    await expect(page.getByTestId("page-register")).toBeVisible();
    await page.getByTestId("register-email").fill(email);
    await page.getByTestId("register-name").fill("林老闆");
    await page.getByTestId("register-password").fill(PASSWORD);
    await page.getByTestId("register-submit").click();
    await expect(page.getByTestId("register-sent")).toBeVisible();
    await page.goto(await mailLink(owner.api.request, email, "verify", verifyBefore));
    await expect(page.getByTestId("verify-done")).toBeVisible();
    // 權杖不留在網址列
    expect(page.url()).not.toContain("token=");

    // 登入：還沒有公司，導向建立公司
    await uiLogin(page, { email, name: "林老闆", password: PASSWORD });
    await expect(page.getByTestId("page-company-create")).toBeVisible();
    await page.getByTestId("company-name").fill(company);
    await page.getByTestId("company-tax-id").fill(validTaxId());
    await page.getByTestId("company-industry").selectOption("retail");
    await page.getByTestId("company-create-submit").click();
    await expect(page.getByTestId("page-production-home")).toBeVisible();
    await expect(page.getByTestId("company-switcher")).toContainText(company);

    // 邀請一位業務
    const staffEmail = uniqueEmail("sales");
    const since = await mailSnapshot(owner.api.request, staffEmail);
    await page.goto("/#/company/members");
    await expect(page.getByTestId("page-members")).toBeVisible();
    await page.getByTestId("invite-email").fill(staffEmail);
    await page.getByTestId("invite-role-sales").check();
    await page.getByTestId("invite-submit").click();
    await expect(page.getByTestId("members-notice")).toBeVisible();

    // 業務還沒有帳號：點邀請信的連結，設定名字與密碼後直接進入公司
    const staff = await actor(browser, baseURL!);
    await staff.page.goto(await mailLink(staff.api.request, staffEmail, "accept-invite", since));
    await expect(staff.page.getByTestId("page-accept-invite")).toBeVisible();
    await staff.page.getByTestId("invite-name").fill("陳業務");
    await staff.page.getByTestId("invite-password").fill(PASSWORD);
    await staff.page.getByTestId("invite-signup").click();
    await expect(staff.page.getByTestId("page-production-home")).toBeVisible();
    await expect(staff.page.getByTestId("company-switcher")).toContainText(company);

    // 老闆的成員清單出現這位業務
    await page.reload();
    await expect(page.getByTestId("members-list")).toContainText(staffEmail);
    await expect(page.getByTestId("members-list")).toContainText("陳業務");

    await owner.context.close();
    await staff.context.close();
  });

  test("two staff edit same customer see conflict", async ({ browser, baseURL }) => {
    const owner = await signedIn(browser, baseURL!, "owner", "王老闆");
    const company = await createCompany(owner.api, uniqueName("雙人編輯商行"));
    const customer = uniqueName("好客商行");
    await createCustomer(owner.api, company, customer);

    // 兩位員工各用自己的瀏覽器：業務先存，會計後存
    const first = await actor(browser, baseURL!);
    await inviteAndSignup(owner.api, company, first.api, "sales", "陳小華", ["sales"]);
    const second = await actor(browser, baseURL!);
    await inviteAndSignup(owner.api, company, second.api, "acct", "李會計", ["accountant"]);

    const rowA = await openCrm(first.page, customer);
    const rowB = await openCrm(second.page, customer);
    await rowA.locator('[data-testid^="crm-edit-"]').click();
    await rowB.locator('[data-testid^="crm-edit-"]').click();
    await first.page.getByTestId("crm-field-notes").fill("週三送貨");
    await second.page.getByTestId("crm-field-notes").fill("週五送貨");

    await first.page.getByTestId("crm-save").click();
    await expect(first.page.getByTestId("crm-form")).toHaveCount(0);
    await expect(first.page.getByTestId("crm-stale")).toHaveCount(0);

    await second.page.getByTestId("crm-save").click();
    const stale = second.page.getByTestId("crm-stale");
    await expect(stale).toBeVisible();
    // 會計看得到操作紀錄，提示寫出是誰改的
    await expect(stale).toContainText("陳小華");

    // 重新整理後再改就能存
    await second.page.getByTestId("crm-stale-refresh").click();
    await expect(stale).toHaveCount(0);
    const fresh = second.page.getByTestId("crm-row").filter({ hasText: customer });
    await fresh.locator('[data-testid^="crm-edit-"]').click();
    await expect(second.page.getByTestId("crm-field-notes")).toHaveValue("週三送貨");
    await second.page.getByTestId("crm-field-notes").fill("週三、週五都送貨");
    await second.page.getByTestId("crm-save").click();
    await expect(second.page.getByTestId("crm-form")).toHaveCount(0);
    await expect(second.page.getByTestId("crm-stale")).toHaveCount(0);

    for (const a of [owner, first, second]) await a.context.close();
  });

  test("firm and company engagement both directions and bookkeeper switches company", async ({ browser, baseURL }) => {
    const { ownerA, companyA, companyAName, ownerB, companyB, companyBName, firmOwner, staff } = await world(browser, baseURL!);

    // 建立事務所（介面）
    const firmName = uniqueName("明德記帳事務所");
    const fp = firmOwner.page;
    await fp.goto("/#/firm/new");
    await expect(fp.getByTestId("page-firm-create")).toBeVisible();
    await fp.getByTestId("firm-name").fill(firmName);
    await fp.getByTestId("firm-create-form").locator('button[type="submit"]').click();
    await expect(fp.getByTestId("page-firm-clients")).toBeVisible();
    const firmId = /#\/firm\/([0-9a-f-]{36})/.exec(fp.url())![1];
    await firmOwner.api.me();

    // 邀請同仁，同仁登入後點信中連結加入
    const since = await mailSnapshot(staff.api.request, staff.account.email);
    await fp.goto(`/#/firm/${firmId}/members`);
    await fp.getByTestId("firm-invite-email").fill(staff.account.email);
    await fp.getByTestId("firm-invite-form").locator('button[type="submit"]').click();
    await expect(fp.getByTestId("page-firm-members").getByRole("status")).toBeVisible();
    await staff.page.goto(await mailLink(staff.api.request, staff.account.email, "accept-firm-invite", since));
    await expect(staff.page.getByTestId("page-accept-firm-invite")).toBeVisible();
    await staff.page.getByTestId("firm-invite-accept").click();
    await expect(staff.page.getByTestId("page-firm-clients")).toBeVisible();

    // 方向一：甲公司邀請事務所，事務所在收件匣接受
    const pa = ownerA.page;
    await pa.goto("/#/company/engagements");
    await expect(pa.getByTestId("page-engagements")).toBeVisible();
    await pa.getByTestId("engagement-invite-email").fill(firmOwner.account.email);
    await pa.getByTestId("engagement-invite-submit").click();
    await expect(pa.getByTestId("engagement-invite-sent")).toBeVisible();
    // 對方接受前，公司端只看得到自己寄出的 email
    await expect(pa.getByTestId("outgoing-list")).toContainText(firmOwner.account.email);
    await expect(pa.getByTestId("page-engagements")).not.toContainText(firmName);

    await fp.goto(`/#/firm/${firmId}/engagements`);
    const inbox = fp.getByTestId("firm-inbox");
    await expect(inbox).toContainText(companyAName);
    await inbox.locator("li", { hasText: companyAName }).locator('[data-testid^="engagement-accept-"]').click();
    await expect(fp.locator('[data-testid^="firm-client-"]', { hasText: companyAName })).toBeVisible();

    await pa.reload();
    await expect(pa.locator('[data-testid^="engagement-"]', { hasText: firmName }).first()).toBeVisible();

    // 方向二：事務所邀請乙公司老闆，乙公司在委任清單接受
    await fp.getByTestId("engagement-invite-email").fill(ownerB.account.email);
    await fp.getByTestId("engagement-invite-submit").click();
    await expect(fp.getByTestId("engagement-invite-sent")).toBeVisible();
    const pb = ownerB.page;
    await pb.goto("/#/company/engagements");
    const pending = pb.locator('li[data-testid^="engagement-"]', { hasText: firmName });
    await expect(pending).toBeVisible();
    await pending.locator('[data-testid^="engagement-accept-"]').click();
    await expect(pb.locator('[data-testid^="engagement-accept-"]')).toHaveCount(0);

    // 事務所負責人把兩家都指派給同仁
    await fp.reload();
    const staffId = (await staff.api.me()).accountId;
    for (const name of [companyAName, companyBName]) {
      const row = fp.locator('[data-testid^="firm-client-"]', { hasText: name });
      await expect(row).toBeVisible();
      await row.locator(`[data-testid$="-${staffId}"]`).check();
      await row.locator('[data-testid^="assign-save-"]').click();
      await expect(row).toContainText("吳助理");
    }

    // 同仁（記帳士）從客戶清單進入甲，再切到乙
    const sp = staff.page;
    for (const [id, name] of [
      [companyA, companyAName],
      [companyB, companyBName],
    ]) {
      // 同仁接受邀請後就停在這一頁；重新讀取才會看到之後才指派的客戶
      await sp.goto(`/#/firm/${firmId}`);
      await sp.reload();
      await expect(sp.getByTestId("clients-list")).toContainText(name);
      await sp.getByTestId(`client-open-${id}`).click();
      await expect(sp.getByTestId("page-crm-production")).toBeVisible();
      await expect(sp.getByTestId("company-switcher")).toContainText(name);
      // 記帳士只能查看，沒有新增按鈕
      await expect(sp.getByTestId("crm-create")).toHaveCount(0);
    }
  });

  test("audit shows actions with firm attribution", async ({ browser, baseURL }) => {
    const { ownerB, companyB, companyBName, firmOwner } = await world(browser, baseURL!);
    const customer = uniqueName("老主顧");
    await createCustomer(ownerB.api, companyB, customer);

    // 另一家事務所邀請乙公司，乙公司接受
    const firmName = uniqueName("誠信記帳事務所");
    const firm = (await firmOwner.api.ok<{ firm: { id: string } }>("POST", "/api/v1/firm", { name: firmName })).firm.id;
    await firmOwner.api.me();
    await firmOwner.api.ok("POST", `/api/v1/firm/${firm}/engagements/invite`, { email: ownerB.account.email });
    const list = (await (await ownerB.api.get("/api/v1/company/engagements", companyB)).json()) as {
      engagements: { id: string; status: string; firm: { id: string } }[];
    };
    const pending = list.engagements.find((e) => e.firm.id === firm && e.status === "pending");
    expect(pending, "乙公司收到這家事務所的委任邀請").toBeTruthy();
    await ownerB.api.ok("POST", `/api/v1/company/engagements/${pending!.id}/accept`, {}, { company: companyB });

    // 記帳士從這家事務所的客戶清單進入乙公司
    const fp = firmOwner.page;
    await fp.goto(`/#/firm/${firm}`);
    await fp.reload();
    await fp.getByTestId(`client-open-${companyB}`).click();
    await expect(fp.getByTestId("page-crm-production")).toBeVisible();
    await expect(fp.getByTestId("company-switcher")).toContainText(companyBName);
    await expect(fp.getByTestId("crm-row").filter({ hasText: customer })).toBeVisible();

    // 老闆在操作紀錄看到：自己新增客戶，以及記帳士「代表事務所」進入公司
    const page = ownerB.page;
    await page.goto("/#/company/audit");
    await page.reload();
    await expect(page.getByTestId("page-audit")).toBeVisible();
    const sentences = page.getByTestId("audit-sentence");
    await expect(sentences.filter({ hasText: customer }).first()).toContainText("乙公司老闆");
    // 代表事務所的紀錄（事務所名稱由後端一併回傳）：這家事務所寄出的委任邀請，
    // 以及記帳士以委任身分「進入了這家公司」。同一位負責人的另一家事務所（上一個測試）也委任了乙公司，
    // 切換公司時代表的是哪一家由後端的有效角色決定，這裡只檢查動作與人
    const byFirm = sentences.filter({ hasText: `代表 ${firmName}` });
    await expect(byFirm.filter({ hasText: "新增了記帳委任" }).first()).toHaveText(`張記帳士（代表 ${firmName}）新增了記帳委任`);
    await expect(sentences.filter({ hasText: /^張記帳士（代表 .+）進入了這家公司$/ }).first()).toBeVisible();

    // 依動作篩選：只看「新增客戶」
    const filter = page.getByTestId("audit-filter-event");
    const createOption = filter.locator("option", { hasText: "新增客戶" });
    await expect(createOption).toBeAttached();
    await filter.selectOption({ label: (await createOption.textContent())!.trim() });
    await page.locator("form", { has: filter }).locator('button[type="submit"]').click();
    await expect(sentences.filter({ hasText: customer }).first()).toBeVisible();
    await expect(sentences.filter({ hasText: `代表 ${firmName}` })).toHaveCount(0);
  });

  test("simulation-only features absent", async ({ browser, baseURL }) => {
    const { ownerA: owner, companyA: company } = await world(browser, baseURL!);
    const page = owner.page;
    // 子專案 2A 起正式模式有自己的「匯入門市銷售」（零售），只排除模擬模式的備份匯入
    const forbidden = /補測試幣|清除工作區|清除這個工作區|匯入(?!門市銷售)|流程教學|模擬幣|SIM JSON/;

    await page.goto("/#/overview");
    await expect(page.getByTestId("page-production-home")).toBeVisible();
    await expect(page.locator("body")).not.toContainText(forbidden);
    await expect(page.getByText("正式環境").first()).toBeVisible();

    // 模擬模式專用的頁面一律回到首頁
    for (const path of ["/#/settings", "/#/learning", "/#/build", "/#/m/wallets", "/#/administration"]) {
      await page.goto(path);
      await expect(page).toHaveURL(/#\/overview$/);
      await expect(page.getByTestId("page-production-home")).toBeVisible();
      await expect(page.locator("body")).not.toContainText(forbidden);
    }

    // 直接呼叫 API 也是 404，而且是「正式版不提供」，不是路徑打錯
    const api = owner.api;
    const unavailable = async (res: Awaited<ReturnType<typeof api.get>>, label: string) => {
      expect(res.status(), label).toBe(404);
      const body = (await res.json()) as { error?: { code?: string } };
      expect(body.error?.code, label).toBe("not_available_in_production");
    };
    const fakeId = "00000000-0000-4000-8000-000000000000";
    const writes: [string, unknown][] = [
      [`/api/v1/wallets/${fakeId}/fund`, { amount: 1000 }],
      ["/api/v1/wallets", { name: "測試" }],
      ["/api/v1/workspace/clear", {}],
      ["/api/v1/backup/import", {}],
      ["/api/v1/administration/demo", {}],
      ["/api/v1/learning/sales/start", {}],
    ];
    for (const [path, body] of writes) {
      await unavailable(await api.send("POST", path, body, { company }), `POST ${path}`);
    }
    for (const path of ["/api/v1/learning", "/api/v1/backup/export", "/api/v1/backup/launch-kit"]) {
      await unavailable(await api.get(path, company), `GET ${path}`);
    }
  });

  test("mobile 390px login and customer list usable", async ({ browser, baseURL }) => {
    const { ownerA: setup, companyA: company } = await world(browser, baseURL!);
    const customer = uniqueName("手機客戶");
    await createCustomer(setup.api, company, customer);

    const mobile = await actor(browser, baseURL!, { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    const page = mobile.page;
    const noSideScroll = async () => {
      const width = await page.evaluate(() => document.documentElement.scrollWidth);
      expect(width).toBeLessThanOrEqual(390);
    };

    await page.goto("/#/login");
    await expect(page.getByTestId("login-submit")).toBeInViewport();
    await noSideScroll();
    await uiLogin(page, setup.account);
    await expect(page.getByTestId("page-production-home")).toBeVisible();
    await noSideScroll();

    const row = await openCrm(page, customer);
    await expect(row).toBeInViewport();
    await noSideScroll();
    // 手機上也能搜尋與新增
    await page.getByTestId("crm-search").fill(customer);
    await page.getByTestId("crm-search").press("Enter");
    await expect(page.getByTestId("crm-row")).toHaveCount(1);
    await page.getByTestId("crm-create").click();
    await expect(page.getByTestId("crm-form")).toBeVisible();
    await noSideScroll();
    // 實際送出：新增的客戶出現在清單
    const added = uniqueName("手機新增客戶");
    await page.getByTestId("crm-field-name").fill(added);
    await page.getByTestId("crm-save").click();
    await expect(page.getByTestId("crm-form")).toHaveCount(0);
    await page.getByTestId("crm-search").fill(added);
    await page.getByTestId("crm-search").press("Enter");
    await expect(page.getByTestId("crm-row").filter({ hasText: added })).toBeVisible();
    await noSideScroll();

    await mobile.context.close();
  });

  test("forged X-Forwarded-For is not trusted", async ({ browser, baseURL }) => {
    const { ownerA: owner, companyA: company } = await world(browser, baseURL!);
    // 用偽造的 X-Forwarded-For 登入：後端只信任前端 nginx 加上的連線來源，稽核紀錄的 IP 不是偽造值
    const forged = "203.0.113.77";
    const spoof = await actor(browser, baseURL!, { extraHTTPHeaders: { "X-Forwarded-For": forged } });
    const session = await spoof.api.login(owner.account);
    const query = `/api/v1/company/audit?event=auth.login&account=${session.accountId}&limit=1`;
    const res = await owner.api.get(query, company);
    expect(res.ok(), `GET ${query} → ${res.status()}`).toBeTruthy();
    const [latest] = ((await res.json()) as { items: { ip: string | null }[] }).items;
    expect(latest, "剛才的登入寫入了稽核紀錄").toBeTruthy();
    expect(latest.ip).toBeTruthy();
    expect(latest.ip).not.toContain("203.0.113.");
    await spoof.context.close();
  });
});
