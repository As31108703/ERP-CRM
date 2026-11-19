import { expect, test } from "@playwright/test";
import { expectStubEvent, openApi, stubHookPath, websiteStubProblem, websiteStubSecret, WEBSITE_STUB_URL } from "./production";
import { buildFullWorkspace } from "./workspace";

/**
 * 沙盒情境（子專案 5 Task 18，模擬模式）：建立工作區 → 開發者頁產生 erp_test_ 金鑰、設定指向官網替身
 * 的 webhook → 以金鑰建單 → 頁面「模擬出貨」（貼上沙盒金鑰）→ 官網替身收到帶單號的 order.shipped；
 * 同一把金鑰呼叫正式環境回 401 `api_key_wrong_environment`；`/developers` 不登入也能讀。
 *
 * 沙盒的 webhook 需要模擬模式的後端設定 `APP__SECRET_KEY`（docker compose 的模擬模式沒有設定，會回
 * 409 `sandbox_secret_unavailable`），也要設 `INTEGRATIONS__WEBHOOK_STUB_HOST` 讓 webhook 送得到本機的
 * 替身，所以只對專用的 e2e 環境執行：`E2E_WEBSITE_STUB_URL`（沒有預設值、只能是本機）沒設時整個檔案略過。
 * 正式環境的檢查另需 `E2E_PROD_BASE_URL`，沒設時只略過那一步。
 */

test.skip(websiteStubProblem() !== null, websiteStubProblem() ?? "");

test("sandbox › open api order, simulate shipping and webhook", async ({ page, request, browser }, info) => {
  test.setTimeout(180_000);
  const baseURL = info.project.use.baseURL as string;
  await buildFullWorkspace(page, `沙盒官網${Date.now().toString(36).slice(-4)}`);

  await page.goto("/#/sandbox/developer");
  await expect(page.getByTestId("page-developer")).toBeVisible();
  await expect(page.getByTestId("sandbox-banner")).toBeVisible();
  await page.getByTestId("dev-advanced-toggle").click();

  // 沙盒金鑰（erp_test_，只顯示一次）
  await page.getByTestId("key-new").click();
  await page.getByTestId("key-name").fill("沙盒官網");
  await page.getByTestId("key-create-submit").click();
  await expect(page.getByTestId("secret-dialog")).toBeVisible();
  const key = (await page.getByTestId("secret-value").innerText()).trim();
  expect(key).toMatch(/^erp_test_/);
  await page.getByTestId("secret-saved").check();
  await page.getByTestId("secret-close").click();

  // webhook 指向官網替身
  const path = stubHookPath("sandbox");
  await page.getByTestId("webhook-new").click();
  await page.getByTestId("webhook-url").fill(`${WEBSITE_STUB_URL}${path}`);
  for (const e of ["order.accepted", "order.shipped"]) await page.getByTestId(`webhook-event-${e}`).check();
  await page.getByTestId("webhook-create-submit").click();
  await expect(page.getByTestId("secret-dialog")).toBeVisible();
  const secret = (await page.getByTestId("secret-value").innerText()).trim();
  await websiteStubSecret(request, path, secret);
  await page.getByTestId("secret-saved").check();
  await page.getByTestId("secret-close").click();

  // 以金鑰查商品、建單
  const products = await openApi(request, baseURL, key, "GET", "/products");
  expect(products.ok(), await products.text()).toBeTruthy();
  const code = ((await products.json()) as { items: { code: string }[] }).items[0]?.code;
  expect(code, "沙盒工作區沒有商品").toBeTruthy();
  const id = `SB${Date.now().toString(36)}`;
  const body = {
    external_order_id: id,
    placed_at: new Date().toISOString(),
    payment: { status: "paid", paid_at: new Date().toISOString(), method_note: "信用卡" },
    recipient: { name: "陳收件", phone: "0922333444", address: "臺北市中正區測試路 1 號" },
    fulfillment: { kind: "seller_home" },
    lines: [{ code, quantity: 1, unit_price_cents: 15000 }],
    amounts: { items_total: 150, shipping_fee_buyer: 60, order_total: 210 },
  };
  const created = await openApi(request, baseURL, key, "POST", "/orders", body);
  expect(created.status(), await created.text()).toBe(201);
  await expectStubEvent(request, path, "order.accepted", (e) => e.data?.order?.external_order_id === id);

  // 頁面「模擬出貨」：貼上沙盒金鑰與官網訂單編號
  await page.getByTestId("sandbox-simulate-key").fill(key);
  await page.getByTestId("sandbox-simulate-order").fill(id);
  await page.getByTestId("sandbox-simulate-ship").click();
  await expect(page.getByTestId("sandbox-simulate-result")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId("sandbox-simulate-key")).toHaveValue("");
  const shipped = await expectStubEvent(request, path, "order.shipped", (e) => e.data?.order?.external_order_id === id);
  expect(shipped.data?.shipment?.tracking_number).toBeTruthy();

  // 同一把沙盒金鑰呼叫正式環境：401 api_key_wrong_environment
  const prod = process.env.E2E_PROD_BASE_URL;
  if (prod) {
    const res = await openApi(request, prod, key, "GET", `/orders/${id}`);
    expect(res.status()).toBe(401);
    expect(((await res.json()) as { error: { code: string } }).error.code).toBe("api_key_wrong_environment");
  }

  // 串接文件不登入也能讀
  const guest = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei" });
  const docs = await guest.newPage();
  await docs.goto("/#/developers");
  await expect(docs.getByTestId("page-developers-docs")).toBeVisible();
  await expect(docs.getByTestId("docs-endpoints")).toBeVisible();
  await guest.close();
});
