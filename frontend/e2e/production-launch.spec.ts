import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { expect, test, type Browser, type BrowserContext, type Page } from "@playwright/test";
import {
  apiGet,
  chartOfAccounts,
  confirmedOrder,
  createCompany,
  downloaded,
  engageFirm,
  inviteAndSignup,
  launchEnvProblem,
  mailSnapshot,
  mailText,
  PASSWORD,
  platformLogin,
  platformWrite,
  PLATFORM_BASE_URL,
  ProdApi,
  prodTool,
  registerVerified,
  runJobOnce,
  shipOrder,
  taipeiDay,
  uiLogin,
  uniqueEmail,
  uniqueName,
  unzip,
  validTaxId,
  xlsxSheets,
  type Account,
} from "./production";

/**
 * 子專案 6 的端對端情境：搬遷精靈、試用到期與帳單、平台後台與支援授權、停止訂閱與匯出包、個資請求、
 * 條款同意。只對專用的 e2e 環境執行（`scripts/e2e_launch.sh up`，主機上的後端、背景工作程序與前端，
 * 全新的資料庫與自己的 Mailpit；裁定 R-38），絕對不要指向你平常使用的 docker compose 環境。
 *
 * - 需要 E2E_PROD_BASE_URL、E2E_MAILPIT_URL（production-target 檢查）與 E2E_PROD_CLI、E2E_PROD_TOOL、
 *   E2E_PLATFORM_BASE_URL（沒設定時整個檔案略過）。
 * - 每個情境都用新的 email、公司名稱與統一編號；平台管理員由命令列建立一次（同一個資料庫再跑時
 *   沿用狀態目錄記下的帳號）。
 * - 「條款」情境會發布服務條款與隱私權政策，之後這套環境的註冊都要勾選同意（共用的
 *   `registerVerified` 會自動帶上目前的版本），所以放在最後；要重跑其他檔案時請重新 `up` 一套環境。
 * - 搬遷的範例檔在 `fixtures/migration/`（小的 CSV，表頭用範本上的欄位名稱）；科目期初餘額依公司的
 *   科目表（以系統角色找科目）在測試裡產生。
 */

// 營運公司的老闆（`scripts/e2e_launch.sh up` 建立，寫在 e2e.env）
const OPERATOR_EMAIL = process.env.E2E_OPERATOR_EMAIL?.trim() ?? "";
const OPERATOR_PASSWORD = process.env.E2E_OPERATOR_PASSWORD ?? "";
const FIXTURES = fileURLToPath(new URL("./fixtures/migration/", import.meta.url));

interface Actor {
  context: BrowserContext;
  page: Page;
  api: ProdApi;
  account: Account;
}

test.describe.configure({ mode: "serial", timeout: 420_000 });
test.skip(launchEnvProblem() !== null, launchEnvProblem() ?? "");

async function actor(browser: Browser, baseURL: string, tag: string, name: string, viewport?: { width: number; height: number }): Promise<Actor> {
  const context = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei", acceptDownloads: true, ...(viewport ? { viewport } : {}) });
  const page = await context.newPage();
  const api = new ProdApi(context.request, baseURL);
  const account = await registerVerified(api, tag, name);
  await api.login(account);
  return { context, page, api, account };
}

/** 平台管理後台用自己的 context（不同網域，不共用一般使用者的 cookie）。 */
async function platformPage(browser: Browser): Promise<{ context: BrowserContext; page: Page }> {
  const context = await browser.newContext({ baseURL: PLATFORM_BASE_URL, locale: "zh-TW", timezoneId: "Asia/Taipei" });
  const page = await context.newPage();
  await platformLogin(page);
  return { context, page };
}

async function open(page: Page, path: string, testid: string): Promise<void> {
  await page.goto(`/#${path}`);
  await expect(page.getByTestId(testid)).toBeVisible();
}

function fixture(name: string): { name: string; mimeType: string; buffer: Buffer } {
  return { name, mimeType: "text/csv", buffer: readFileSync(`${FIXTURES}${name}`) };
}

function csv(name: string, rows: (string | number)[][]): { name: string; mimeType: string; buffer: Buffer } {
  return { name, mimeType: "text/csv", buffer: Buffer.from(rows.map((r) => r.join(",")).join("\r\n") + "\r\n", "utf-8") };
}

/** 等公司的限制狀態（`/api/v1/limits`）符合條件（背景工作與排程需要一點時間）。 */
async function waitLimits(api: ProdApi, company: string, ok: (l: { write_allowed: boolean; read_only_reason: string | null }) => boolean): Promise<void> {
  await expect(async () => {
    const limits = await apiGet<{ write_allowed: boolean; read_only_reason: string | null }>(api, "/api/v1/limits", company);
    expect(ok(limits), JSON.stringify(limits)).toBe(true);
  }).toPass({ timeout: 60_000 });
}

/** 排一次 `billing.tick` 並立即執行（背景工作程序可能先執行，所以只等結果，不看執行數）。 */
function tick(args: string[]): void {
  prodTool(args);
  runJobOnce("billing.tick");
}

// ── 搬遷精靈 ─────────────────────────────────────────────────────────────

/** 選精靈左邊的一步（`id` 是那一步主要種類的 key，或 opening-date／reconcile／complete）。 */
async function step(page: Page, id: string): Promise<void> {
  await page.getByTestId(`mig-step-${id}`).click();
}

/**
 * 在精靈裡上傳一個檔案並確認匯入，等到寫入完成。表頭和範本的欄位名稱相同時不需要對應欄位；
 * 萬一出現對應畫面，直接沿用系統的建議。
 */
async function importFile(page: Page, kind: string, file: { name: string; mimeType: string; buffer: Buffer }): Promise<void> {
  const panel = page.getByTestId(`mig-kind-${kind}`);
  await panel.getByTestId(`mig-upload-${kind}`).click();
  const wizard = panel.getByTestId("import-wizard");
  await wizard.getByTestId("import-file").setInputFiles(file);
  await expect(wizard.getByTestId("import-review").or(wizard.getByTestId("import-mapping")).or(wizard.getByTestId("import-error"))).toBeVisible();
  if (await wizard.getByTestId("import-error").isVisible()) throw new Error(`上傳 ${file.name} 失敗：${await wizard.getByTestId("import-error").innerText()}`);
  if (await wizard.getByTestId("import-mapping").isVisible()) await wizard.getByTestId("import-map-save").click();
  await expect(wizard.getByTestId("import-review")).toBeVisible();
  await expect(wizard.getByTestId("import-summary")).toContainText("有問題 0 列");
  await wizard.getByTestId("import-confirm").click();
  await expect(wizard.getByTestId("import-done")).toBeVisible({ timeout: 90_000 });
  await expect(page.getByTestId(`mig-batches-${kind}`)).toBeVisible();
}

interface World {
  owner: Actor;
  company: string;
  companyName: string;
  taxId: string;
}

let migration: World;

test.afterAll(async () => {
  await migration?.owner.context.close();
});

test("launch › migration wizard full flow", async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const companyName = uniqueName("晨光商行");
  const taxId = validTaxId();
  const owner = await actor(browser, baseURL, "launch-owner", "林老闆");
  const company = await createCompany(owner.api, companyName, taxId);
  migration = { owner, company, companyName, taxId };
  const { page } = owner;

  // 首頁的捷徑（新手引導的第一步）帶到「從舊系統搬資料」
  await open(page, "/", "page-production-home");
  await page.getByRole("link", { name: /從舊系統搬資料/ }).first().click();
  await expect(page.getByTestId("page-migration")).toBeVisible();

  // 1. 開帳日：從沒改過時預設下個月 1 號，存檔
  await step(page, "opening-date");
  const nextFirst = `${taipeiDay().slice(0, 7)}-01`.replace(/^(\d{4})-(\d{2})/, (_m, y: string, mo: string) => (mo === "12" ? `${Number(y) + 1}-01` : `${y}-${String(Number(mo) + 1).padStart(2, "0")}`));
  await expect(page.getByTestId("mig-opening-input")).toHaveValue(nextFirst);
  await page.getByTestId("mig-opening-save").click();
  const [y, m] = nextFirst.split("-").map(Number);
  await expect(page.getByTestId("mig-opening-current")).toHaveText(`目前的開帳日：${y}/${m}/1`);

  // 2. 倉庫（第二個倉庫「中山店」）
  await step(page, "migration.warehouse");
  await importFile(page, "migration.warehouse", fixture("warehouses.csv"));

  // 3. 商品：下載範本（檔名與工作表），上傳條碼重複的檔案 → 列出問題、下載問題清單 → 上傳修正版
  await step(page, "migration.item");
  const items = page.getByTestId("mig-kind-migration.item");
  const [template] = await Promise.all([page.waitForEvent("download"), items.getByTestId("mig-template-migration.item").click()]);
  expect(template.suggestedFilename()).toBe("商品範本.xlsx");
  const sheets = xlsxSheets(await downloaded(template));
  expect(sheets.names).toEqual(["資料", "說明", "範例", "_fields"]);
  expect(sheets.hidden).toEqual(["_fields"]);

  await items.getByTestId("mig-upload-migration.item").click();
  let wizard = items.getByTestId("import-wizard");
  await wizard.getByTestId("import-file").setInputFiles(fixture("items-duplicate-barcode.csv"));
  await expect(wizard.getByTestId("import-review")).toBeVisible();
  await expect(wizard.getByTestId("import-problem-3")).toContainText("第 3 列");
  await expect(wizard.getByTestId("import-problem-3")).toContainText("條碼 4710000000000 和第 2 列重複");
  const [problems] = await Promise.all([page.waitForEvent("download"), wizard.getByTestId("import-problems-download").click()]);
  expect(problems.suggestedFilename()).toMatch(/_問題清單\.csv$/);
  expect((await downloaded(problems)).toString("utf-8")).toContain("和第 2 列重複");
  await items.getByTestId("mig-wizard-close").click();
  await importFile(page, "migration.item", fixture("items.csv"));

  // 4–7. 客戶、供應商、期初庫存（兩個倉庫、一個批號商品）、期初應收、期初應付
  await step(page, "migration.customer");
  await importFile(page, "migration.customer", fixture("customers.csv"));
  await step(page, "migration.supplier");
  await importFile(page, "migration.supplier", fixture("suppliers.csv"));
  await step(page, "migration.opening_stock");
  await importFile(page, "migration.opening_stock", fixture("opening-stock.csv"));
  await step(page, "migration.receivable");
  await importFile(page, "migration.receivable", fixture("receivables.csv"));
  await step(page, "migration.payable");
  await importFile(page, "migration.payable", fixture("payables.csv"));

  // 8. 科目期初餘額：委任記帳事務所，記帳士匯入並過帳開帳傳票（科目以系統角色找，不寫死代碼）
  const bookkeeper = await actor(browser, baseURL, "launch-firm", "王記帳士");
  try {
    const firmId = await engageFirm(owner.api, company, owner.account.email, bookkeeper.api, uniqueName("大明記帳事務所"));
    const chart = await chartOfAccounts(owner.api, company);
    const code = (role: string): string => {
      const found = chart.filter((a) => a.system_roles.includes(role));
      expect(found.length, `找不到角色 ${role} 的科目`).toBe(1);
      return found[0].code;
    };
    // 現金 100,000＋應收 31,500＋存貨 6,250（100×30＋20×100＋50×25）＝應付 15,750＋累積盈虧 122,000
    const balances = csv("科目期初餘額.csv", [
      ["科目代碼", "借方餘額", "貸方餘額"],
      [code("cash"), 100000, ""],
      [code("ar"), 31500, ""],
      [code("inventory_goods"), 6250, ""],
      [code("ap"), "", 15750],
      [code("retained_earnings"), "", 122000],
    ]);
    const bk = bookkeeper.page;
    await bookkeeper.context.clearCookies();
    await uiLogin(bk, bookkeeper.account);
    await bookkeeper.api.me();
    await open(bk, `/firm/${firmId}`, "page-firm-clients");
    await bk.getByTestId(`client-open-${company}`).click();
    await expect(bk.getByTestId("company-switcher")).toContainText(companyName);
    await open(bk, "/erp/migration", "page-migration");
    await step(bk, "migration.account_balance");
    // 「新增科目」不需要：略過
    await bk.getByTestId("mig-skip-migration.account").click();
    await expect(bk.getByTestId("mig-unskip-migration.account")).toBeVisible();
    await importFile(bk, "migration.account_balance", balances);
    await step(bk, "reconcile");
    await bk.getByTestId("mig-recon-post-btn").click();
    await expect(bk.getByTestId("mig-recon-warnings")).toContainText("開帳傳票已經過帳");
    // 完成開帳要公司自己的人按
    await step(bk, "complete");
    await expect(bk.getByTestId("mig-complete-btn")).toBeDisabled();
    await expect(bk.getByTestId("mig-complete-reason")).not.toBeEmpty();
  } finally {
    await bookkeeper.context.close();
  }

  // 老闆在核對頁看到統制科目（應收、應付、存貨）都相符，再完成開帳
  await page.reload();
  await expect(page.getByTestId("page-migration")).toBeVisible();
  // 其他還沒做的種類（組合商品、會員）略過
  for (const [main, kind] of [["migration.item", "migration.bundle_line"], ["migration.supplier", "migration.member"]]) {
    await step(page, main);
    const skip = page.getByTestId(`mig-skip-${kind}`);
    if (await skip.isVisible()) {
      await skip.click();
      await expect(page.getByTestId(`mig-unskip-${kind}`)).toBeVisible();
    }
  }
  await step(page, "reconcile");
  // 應收、應付、商品存貨三個有餘額的統制科目：明細合計與總帳相符（其他統制科目都是 0，也相符）
  await expect(page.getByTestId("mig-recon-controls").locator("li.is-bad")).toHaveCount(0);
  for (const [role, amount] of [["ar", "31,500"], ["ap", "15,750"], ["inventory_goods", "6,250"]]) {
    const card = page.getByTestId(`mig-recon-control-${role}`);
    await expect(card).not.toHaveClass(/is-bad/);
    await expect(card).toContainText(amount);
  }
  await expect(page.getByTestId("mig-recon-trial-balance")).toContainText("試算表平衡，統制科目與明細相符");
  await expect(page.getByTestId("mig-recon-next")).toBeEnabled();
  await page.getByTestId("mig-recon-next").click();
  await step(page, "complete");
  await page.getByTestId("mig-complete-btn").click();
  await expect(page.getByTestId("mig-completed")).toBeVisible();

  // 成本結算頁不再出現「還沒完成開帳」
  await open(page, "/erp/costing/close", "page-cost-close");
  await expect(page.getByTestId("page-cost-close")).not.toContainText("還沒完成開帳");
});

test("launch › mobile preflight", async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const owner = await actor(browser, baseURL, "launch-mobile", "手機老闆", { width: 390, height: 844 });
  try {
    await createCompany(owner.api, uniqueName("小巷商行"));
    const { page } = owner;
    await open(page, "/erp/migration", "page-migration");
    await step(page, "migration.item");
    const items = page.getByTestId("mig-kind-migration.item");
    await items.getByTestId("mig-upload-migration.item").click();
    const wizard = items.getByTestId("import-wizard");
    await wizard.getByTestId("import-file").setInputFiles(fixture("items-duplicate-barcode.csv"));
    await expect(wizard.getByTestId("import-review")).toBeVisible();
    await expect(wizard.getByTestId("import-problem-3")).toContainText("和第 2 列重複");
    // 390px 寬：預檢結果改成卡片，整頁不左右捲動
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow).toBeLessThanOrEqual(0);
  } finally {
    await owner.context.close();
  }
});

test("launch › trial expiry read only and paid back", async ({ browser, request }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const owner = await actor(browser, baseURL, "launch-trial", "試用老闆");
  const platform = await platformPage(browser);
  try {
    const companyName = uniqueName("試用商行");
    const company = await createCompany(owner.api, companyName);
    const { page } = owner;

    // 試用到期日改為昨天後跑 billing.tick → 唯讀
    tick(["trial-ended", "--company", company]);
    await waitLimits(owner.api, company, (l) => !l.write_allowed && l.read_only_reason === "trial_expired");
    await open(page, "/", "page-production-home");
    const band = page.getByTestId("read-only-band");
    await expect(band.getByTestId("read-only-message")).toHaveText("試用已結束，目前只能查詢與匯出。請老闆到『方案與帳單』選擇方案");
    // 儲存被拒絕並說明原因（裁定 U-1）：正式模式的頁面按鈕不會停用，由後端回 403 `read_only`，
    // 頁面顯示同一句話，而且資料沒有寫入
    await open(page, "/m/crm", "page-crm-production");
    await page.getByTestId("crm-create").click();
    const rejectedName = uniqueName("唯讀客戶");
    await page.getByTestId("crm-field-name").fill(rejectedName);
    const [saveRes] = await Promise.all([
      page.waitForResponse((r) => r.request().method() === "POST" && new URL(r.url()).pathname === "/api/v1/crm/customers"),
      page.getByTestId("crm-save").click(),
    ]);
    expect(saveRes.status()).toBe(403);
    expect(((await saveRes.json()) as { error: { code: string } }).error.code).toBe("read_only");
    await expect(page.getByTestId("crm-error")).toContainText("試用已結束，目前只能查詢與匯出");
    const found = await apiGet<{ items: { name: string }[] }>(owner.api, `/api/v1/crm/customers?q=${encodeURIComponent(rejectedName)}&include_archived=true`, company);
    expect(found.items.map((c) => c.name)).not.toContain(rejectedName);

    // 營運人員：標準方案的年繳價格（種子是 0，0 元不能開帳單），再把這家公司改為標準方案年繳
    const pp = platform.page;
    await platformWrite(pp, "PATCH", "/api/v1/platform/plans/standard", { yearly_price: 12000 });
    await pp.goto(`${PLATFORM_BASE_URL}/platform/companies/${company}`);
    await expect(pp.getByTestId("platform-company")).toBeVisible();
    await expect(pp.getByTestId("company-status")).not.toBeEmpty();
    const before = await mailSnapshot(request, owner.account.email);
    await pp.getByTestId("company-plan").click();
    await pp.getByTestId("company-plan-code").selectOption("standard");
    await pp.getByTestId("company-plan-cycle").selectOption("yearly");
    await pp.getByTestId("company-action-submit").click();
    await expect(pp.getByTestId("company-done")).toBeVisible();

    // 開立帳單（背景工作）：營運公司產生出貨單與發票請求，老闆收到帳單信
    runJobOnce("billing.issue_bill");
    const mail = await mailText(request, owner.account.email, /帳單/, before);
    expect(mail).toContain("12,600");
    expect(mail).toContain("e2e 測試銀行");
    await expect(async () => {
      await pp.goto(`${PLATFORM_BASE_URL}/platform/bills?company_id=${company}`);
      await expect(pp.getByTestId("bills-table")).toContainText("待付款");
    }).toPass({ timeout: 60_000 });
    // 營運公司（e2e 環境建立的那一家）有這家公司的出貨單與發票請求
    const opCtx = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei" });
    try {
      const opApi = new ProdApi(opCtx.request, baseURL);
      const session = await opApi.login({ email: OPERATOR_EMAIL, password: OPERATOR_PASSWORD, name: "營運公司" });
      const opCompany = session.companies[0].id;
      const shipments = await apiGet<{ items: unknown[] }>(opApi, "/api/v1/sales/shipments?limit=200", opCompany);
      expect(JSON.stringify(shipments.items)).toContain(companyName);
      const requests = await apiGet<{ items: { content?: Record<string, unknown> }[] }>(opApi, "/api/v1/erp/invoice-requests?limit=200", opCompany);
      expect(JSON.stringify(requests.items)).toContain(companyName);
    } finally {
      await opCtx.close();
    }

    // 平台後台登記收款 → 公司恢復可寫
    const row = pp.getByTestId("bills-table").locator("tbody tr").first();
    await row.getByRole("button", { name: "登記收款" }).click();
    await pp.getByTestId("bill-action-text").fill("e2e 匯款 0001");
    await pp.getByTestId("bill-action-submit").click();
    await expect(pp.getByTestId("bills-done")).toBeVisible();
    await waitLimits(owner.api, company, (l) => l.write_allowed);
    await page.reload();
    await expect(page.getByTestId("page-crm-production")).toBeVisible();
    await expect(page.getByTestId("read-only-band")).toHaveCount(0);
    await page.getByTestId("crm-create").click();
    const customerName = uniqueName("恢復後的客戶");
    await page.getByTestId("crm-field-name").fill(customerName);
    await page.getByTestId("crm-save").click();
    await expect(page.getByTestId("crm-row").filter({ hasText: customerName })).toBeVisible();
  } finally {
    await platform.context.close();
    await owner.context.close();
  }
});

test("launch › platform list hides business data and support grant", async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const owner = await actor(browser, baseURL, "launch-support", "支援老闆");
  const platform = await platformPage(browser);
  try {
    const companyName = uniqueName("晴天商行");
    const taxId = validTaxId();
    const company = await createCompany(owner.api, companyName, taxId);
    const customerName = uniqueName("祕密客戶");
    const customer = (await owner.api.ok<{ result: string }>("POST", "/api/v1/crm/customers", { name: customerName }, { company })).result;
    const item = (await owner.api.ok<{ result: string }>("POST", "/api/v1/inventory/items", { name: "茉莉綠茶", sale_price_minor: 5000 }, { company })).result;
    const houses = await apiGet<{ items: { id: string; name: string }[] }>(owner.api, "/api/v1/inventory/warehouses", company);
    const main = houses.items.find((h) => h.name === "總倉")!.id;
    const opening = await owner.api.ok<{ result: string }>("POST", "/api/v1/inventory/openings", { lines: [{ item_id: item, warehouse_id: main, qty: "50", unit_cost_minor: 2000 }] }, { company });
    const ob = await apiGet<{ row_version: number }>(owner.api, `/api/v1/inventory/openings/${opening.result}`, company);
    await owner.api.ok("POST", `/api/v1/inventory/openings/${opening.result}/post`, {}, { company, recordVersion: ob.row_version });
    const order = await confirmedOrder(owner.api, company, [{ item_id: item, qty: "2", unit_price_minor: 5000 }], { customer_id: customer });
    const shipment = await shipOrder(owner.api, company, order);

    // 平台公司清單：搜尋統一編號，只有公司層級的欄位，沒有客戶名稱
    const pp = platform.page;
    await pp.goto(`${PLATFORM_BASE_URL}/platform/companies`);
    await pp.getByTestId("companies-q").fill(taxId);
    await pp.getByTestId("companies-search").click();
    const listRow = pp.getByTestId(`company-row-${company}`);
    await expect(listRow).toContainText(companyName);
    await expect(pp.getByTestId("platform-companies")).not.toContainText(customerName);
    await pp.goto(`${PLATFORM_BASE_URL}/platform/companies/${company}`);
    await expect(pp.getByTestId("platform-company")).toBeVisible();
    await expect(pp.getByTestId("platform-company")).not.toContainText(customerName);

    // 老闆建立 24 小時的支援授權
    const { page } = owner;
    await open(page, "/company/support", "page-support-grants");
    await page.getByTestId("support-hours-24").locator("input").check();
    await page.getByTestId("support-submit").click();
    await expect(page.getByTestId("support-grants")).toContainText("24");

    // 對照：老闆自己看同一張出貨單時有可以按的寫入按鈕
    const writeButtons = (p: Page) => p.locator("main button:enabled", { hasText: /過帳|作廢|修改|新增|儲存|刪除|開立/ });
    await page.goto(`/#/erp/sales/shipments/${shipment.id}`);
    await expect(page.getByText(shipment.docNo).first()).toBeVisible();
    await expect(writeButtons(page).first()).toBeVisible();

    // 營運人員按「進入」開新分頁：支援檢視看得到出貨單，寫入一律停用
    await pp.goto(`${PLATFORM_BASE_URL}/platform/support`);
    const grants = pp.getByTestId("support-grants");
    await expect(grants).toContainText(companyName);
    // 這套環境可能還有其他公司的授權：找這家公司的那一列
    const enter = grants.locator('[data-testid^="support-grant-"]').filter({ hasText: companyName }).locator('[data-testid^="support-enter-"]');
    const [tab] = await Promise.all([platform.context.waitForEvent("page"), enter.click()]);
    await tab.waitForLoadState();
    await expect(tab.getByTestId("page-support-entry")).toBeVisible();
    await tab.getByTestId("support-enter").click();
    await expect(tab.getByTestId("support-band")).toBeVisible();
    await expect(tab.getByTestId("support-band-text")).toContainText("平台支援人員檢視中（唯讀");
    await tab.goto(`${baseURL}/#/erp/sales/shipments/${shipment.id}`);
    await expect(tab.getByText(shipment.docNo).first()).toBeVisible();
    // 支援身分只有查看的權限：出貨單上沒有可以按的寫入按鈕（過帳、作廢、修改、新增、儲存）
    await expect(writeButtons(tab)).toHaveCount(0);
    // 就算繞過畫面直接送出寫入，後端也一律拒絕（403 `support_read_only`），資料沒有寫入
    const support = (await (await tab.request.get(`${baseURL}/api/v1/support/session`)).json()) as { grant_id: number; company_id: string };
    expect(support.company_id).toBe(company);
    const supportName = uniqueName("支援寫入");
    const attempt = await tab.request.post(`${baseURL}/api/v1/crm/customers`, {
      headers: { Origin: new URL(baseURL).origin, "Content-Type": "application/json", "X-Company-Id": company, "X-Support-Grant": String(support.grant_id), "Idempotency-Key": randomUUID() },
      data: JSON.stringify({ name: supportName }),
    });
    expect(attempt.status()).toBe(403);
    expect(((await attempt.json()) as { error: { code: string } }).error.code).toBe("support_read_only");
    const after = await apiGet<{ items: { name: string }[] }>(owner.api, `/api/v1/crm/customers?q=${encodeURIComponent(supportName)}&include_archived=true`, company);
    expect(after.items.map((c) => c.name)).not.toContain(supportName);
    await tab.close();

    // 老闆的操作紀錄：平台支援人員查看了這張出貨單
    await open(page, "/company/audit", "page-audit");
    await expect(page.getByTestId("audit-sentence").filter({ hasText: "平台支援人員" }).filter({ hasText: `查看了出貨單 ${shipment.docNo}` }).first()).toBeVisible();
  } finally {
    await platform.context.close();
    await owner.context.close();
  }
});

test("launch › cancel and export", async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const owner = await actor(browser, baseURL, "launch-cancel", "停用老闆");
  try {
    const company = await createCompany(owner.api, uniqueName("秋楓商行"));
    const { page } = owner;
    await open(page, "/company/billing", "page-billing");

    // 停止訂閱：第 1 段看說明，第 2 段申請並下載匯出包、勾選後才能送出
    await page.getByTestId("billing-cancel").click();
    const dialog = page.getByTestId("cancel-dialog");
    await expect(dialog.getByTestId("cancel-explain")).not.toBeEmpty();
    await page.getByTestId("cancel-next").click();
    await expect(page.getByTestId("cancel-submit")).toBeDisabled();
    await expect(dialog.getByTestId("cancel-confirm")).toBeDisabled();
    await dialog.getByTestId("export-request").click();
    const ready = dialog.locator('[data-testid^="export-download-"]').first();
    await expect(async () => {
      await dialog.getByTestId("export-refresh").click();
      await expect(ready).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 120_000 });
    const [pkg] = await Promise.all([page.waitForEvent("download"), ready.click()]);
    const files = unzip(await downloaded(pkg));
    expect([...files.keys()]).toEqual(expect.arrayContaining(["README.pdf", "data.json"]));
    expect(files.get("README.pdf")!.subarray(0, 4).toString("latin1")).toBe("%PDF");
    JSON.parse(files.get("data.json")!.toString("utf-8"));
    await dialog.getByTestId("cancel-confirm").check();
    await page.getByTestId("cancel-submit").click();
    await expect(page.getByTestId("billing-cancel-requested")).toBeVisible();

    // 本期（試用期）結束後轉為唯讀，色帶顯示還剩幾天可以下載完整資料
    tick(["trial-ended", "--company", company]);
    await waitLimits(owner.api, company, (l) => !l.write_allowed && l.read_only_reason === "cancelled");
    await page.reload();
    await expect(page.getByTestId("read-only-message")).toContainText("已停止訂閱");
    await expect(page.getByTestId("read-only-days")).toHaveText(/還有 \d+ 天可以下載完整資料/);
  } finally {
    await owner.context.close();
  }
});

test("launch › privacy request", async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const owner = await actor(browser, baseURL, "launch-privacy", "個資老闆");
  const accountantCtx = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei", acceptDownloads: true });
  const salesCtx = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei" });
  try {
    const company = await createCompany(owner.api, uniqueName("春日商行"));
    const accountantApi = new ProdApi(accountantCtx.request, baseURL);
    const salesApi = new ProdApi(salesCtx.request, baseURL);
    await inviteAndSignup(owner.api, company, accountantApi, "launch-acct", "李會計", ["accountant"]);
    await inviteAndSignup(owner.api, company, salesApi, "launch-sales", "周業務", ["sales"]);

    // 當事人：同一支手機的客戶、會員與一張訂單（訂單的買方快照）
    const phone = `09${String(Date.now()).slice(-8)}`;
    const person = uniqueName("吳小姐");
    const customer = (await owner.api.ok<{ result: string }>("POST", "/api/v1/crm/customers", { name: person, phone, email: uniqueEmail("subject") }, { company })).result;
    await owner.api.ok("POST", "/api/v1/retail/members", { name: person, phone }, { company });
    const item = (await owner.api.ok<{ result: string }>("POST", "/api/v1/inventory/items", { name: "玫瑰花茶", sale_price_minor: 3000 }, { company })).result;
    const order = await confirmedOrder(owner.api, company, [{ item_id: item, qty: "1", unit_price_minor: 3000 }], {
      customer_id: customer,
      buyer: { name: person, phone, email: null, address: "臺北市大安區復興南路一段 1 號" },
    });

    // 會計輸入手機 → 看到客戶、會員、訂單 → 匯出給當事人 → 停止利用並遮蔽
    // 以邀請建立帳號時已經登入（cookie 與頁面共用）
    const page = await accountantCtx.newPage();
    await open(page, "/company/privacy", "page-privacy");
    await page.getByTestId("privacy-create-open").click();
    await page.getByTestId("privacy-create-kind").selectOption({ index: 0 });
    await page.getByTestId("privacy-create-received").fill(taipeiDay());
    await page.getByTestId("privacy-create-note").fill("當事人來電，核對過生日與最近一次消費");
    await page.getByTestId("privacy-create-key-kind").selectOption("phone");
    await page.getByTestId("privacy-create-key-value").fill(phone);
    await page.getByTestId("privacy-create-submit").click();
    await expect(page.getByTestId("privacy-done")).toBeVisible();
    await page.locator('[data-testid^="privacy-work-"]').first().click();
    const work = page.getByTestId("privacy-work");
    await work.getByTestId("lookup-kind").selectOption("phone");
    await work.getByTestId("lookup-value").fill(phone);
    await work.getByTestId("lookup-submit").click();
    const groups = work.getByTestId("lookup-group");
    await expect(groups.filter({ hasText: "客戶" })).toBeVisible();
    await expect(groups.filter({ hasText: "會員" })).toBeVisible();
    await expect(groups.filter({ hasText: "訂單" })).toBeVisible();
    const [subjectFile] = await Promise.all([page.waitForEvent("download"), work.getByTestId("privacy-export").click()]);
    expect((await downloaded(subjectFile)).length).toBeGreaterThan(0);
    await work.getByTestId("privacy-stop-use").click();
    await expect(work.getByTestId("erase-plan")).toBeVisible();
    await expect(work.getByTestId("retain-until").first()).toContainText("保留至");
    await work.getByTestId("erase-start").click();
    await work.getByTestId("erase-confirm").click();
    await expect(page.getByTestId("privacy-done")).toContainText("已遮蔽");

    // 客戶頁顯示遮蔽後的值；業務看訂單時看不到買方姓名
    const ERASED = "［已依當事人請求刪除］";
    const record = JSON.stringify(await apiGet(owner.api, `/api/v1/crm/records/${customer}`, company));
    expect(record).toContain(ERASED);
    expect(record).not.toContain(phone);
    await open(page, "/m/crm", "page-crm-production");
    await page.getByTestId("crm-show-archived").check();
    await expect(page.getByTestId("crm-row").filter({ hasText: ERASED }).first()).toBeVisible();
    await expect(page.getByTestId("page-crm-production")).not.toContainText(phone);
    const sp = await salesCtx.newPage();
    const orderDoc = await apiGet<{ doc_no: string }>(owner.api, `/api/v1/sales/sales-orders/${order}`, company);
    await sp.goto(`/#/erp/sales/orders/${order}`);
    await expect(sp.getByText(orderDoc.doc_no).first()).toBeVisible();
    await expect(sp.locator("body")).not.toContainText(person);
  } finally {
    await accountantCtx.close();
    await salesCtx.close();
    await owner.context.close();
  }
});

test("launch › legal acceptance", async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  // 先有一個既有帳號（條款發布前註冊）
  const existing = await actor(browser, baseURL, "launch-legal-old", "老帳號");
  await createCompany(existing.api, uniqueName("老店"));
  await existing.context.clearCookies();
  const platform = await platformPage(browser);
  const fresh = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei" });
  try {
    // 平台發布服務條款與隱私權政策 v1（不是重大變更）
    for (const kind of ["terms", "privacy"]) {
      await platformWrite(platform.page, "POST", "/api/v1/platform/legal", { kind, content_md: `# ${kind} v1\n\ne2e 測試用的條款內容。` });
    }
    // 新註冊必須勾選同意
    const page = await fresh.newPage();
    await page.goto("/#/register");
    await expect(page.getByTestId("page-register")).toBeVisible();
    await page.getByTestId("register-email").fill(uniqueEmail("launch-legal-new"));
    await page.getByTestId("register-name").fill("新帳號");
    await page.getByTestId("register-password").fill(PASSWORD);
    const terms = page.getByTestId("register-accept-terms");
    const privacy = page.getByTestId("register-accept-privacy");
    await expect(terms).toBeVisible();
    await expect(privacy).toBeVisible();
    // 沒勾選就送出：畫面先擋下並說明，不會送出註冊請求
    let registerCalls = 0;
    page.on("request", (r) => {
      if (r.method() === "POST" && new URL(r.url()).pathname === "/api/v1/auth/register") registerCalls += 1;
    });
    await page.getByTestId("register-submit").click();
    await expect(page.getByTestId("register-error")).toHaveText("請先閱讀並勾選同意「服務條款」、「隱私權政策」。");
    expect(registerCalls).toBe(0);
    await terms.check();
    await privacy.check();
    await page.getByTestId("register-submit").click();
    await expect(page.getByTestId("register-sent")).toBeVisible();
    expect(registerCalls).toBe(1);

    // 重大變更 v2：既有帳號登入先看到同意畫面（差異摘要），可以先去匯出資料
    await platformWrite(platform.page, "POST", "/api/v1/platform/legal", {
      kind: "terms",
      content_md: "# terms v2\n\n新增資料保存期間的說明。",
      material_change: true,
      summary: "新增資料保存期間的說明",
    });
    const ep = existing.page;
    await uiLogin(ep, existing.account);
    const gate = ep.getByTestId("legal-gate");
    await expect(gate).toBeVisible();
    await expect(gate.getByTestId("legal-gate-item-terms")).toContainText("新增資料保存期間的說明");
    await expect(gate.getByTestId("legal-gate-accept-terms")).toBeVisible();
    // 還不想同意：可以先去匯出資料（唯讀瀏覽）
    await gate.getByTestId("legal-gate-export").click();
    await expect(ep.getByTestId("legal-gate")).toHaveCount(0);
    await expect(ep.getByTestId("export-panel")).toBeVisible();
    // 頂端仍提醒還沒同意，可以回去檢視並同意
    await expect(ep.getByTestId("legal-gate-band")).toBeVisible();
    await ep.getByTestId("legal-gate-resume").click();
    // 這個帳號在本情境發布條款之前註冊（新的一套環境，見 README）：服務條款 v2 與隱私權政策 v1 都要同意
    await expect(gate.locator('[data-testid^="legal-gate-item-"]')).toHaveCount(2);
    await ep.getByTestId("legal-gate-accept-terms").click();
    await expect(ep.getByTestId("legal-gate-item-terms")).toHaveCount(0);
    await expect(ep.getByTestId("legal-gate-item-privacy")).toBeVisible();
    await ep.getByTestId("legal-gate-accept-privacy").click();
    await expect(ep.getByTestId("legal-gate")).toHaveCount(0);
    await expect(ep.getByTestId("legal-gate-band")).toHaveCount(0);
  } finally {
    await fresh.close();
    await platform.context.close();
    await existing.context.close();
  }
});
