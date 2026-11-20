import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";
import { downloaded, ProdApi, uiLogin, uniqueEmail, uniqueName, unzip } from "./production";

/**
 * 自架版的端對端情境（子專案 6）：授權頁尾與上傳、診斷包預覽與下載。
 *
 * 只對專用的 e2e 環境執行（`scripts/e2e_launch.sh up`）：自架版的後端在主機上執行
 * （`APP__DEPLOYMENT=self_hosted`、後端目錄的 `.dev-image` 標記檔加上 `LICENSE_TEST_PUBLIC_KEYS`
 * 的測試公鑰，裁定 R-34、R-38），老闆帳號由 `create-owner` 建立，測試用的授權檔先以測試私鑰簽好。
 * 需要的環境變數（e2e.env）：E2E_SELF_BASE_URL、E2E_SELF_OWNER_EMAIL、E2E_SELF_OWNER_PASSWORD、
 * E2E_SELF_LICENSE_FILE；沒設定時整個檔案略過。授權上傳後就不再是試用，所以同一套環境只能跑一次
 * （重新 `up` 會建立新的資料庫）。
 */

const BASE = process.env.E2E_SELF_BASE_URL?.trim() ?? "";
const OWNER = { email: process.env.E2E_SELF_OWNER_EMAIL?.trim() ?? "", password: process.env.E2E_SELF_OWNER_PASSWORD ?? "", name: "自架老闆" };
const LICENSE_FILE = process.env.E2E_SELF_LICENSE_FILE?.trim() ?? "";

function problem(): string | null {
  if (!BASE || !OWNER.email || !OWNER.password || !LICENSE_FILE) {
    return "自架版的端對端測試需要 scripts/e2e_launch.sh up 產生的 e2e.env（E2E_SELF_BASE_URL、E2E_SELF_OWNER_EMAIL、E2E_SELF_OWNER_PASSWORD、E2E_SELF_LICENSE_FILE）";
  }
  if (["18080", "18081"].includes(new URL(BASE).port)) return "E2E_SELF_BASE_URL 不能指向你平常使用的 docker compose 環境";
  return null;
}

test.describe.configure({ mode: "serial", timeout: 180_000 });
test.skip(problem() !== null, problem() ?? "");

/** 授權檔的內容（`base64url(payload).簽章`）：頁尾要顯示的名稱、統一編號、方案與到期日。 */
function licensePayload(): { licensee_name: string; licensee_tax_id: string; plan: string; expires_at: string } {
  const text = readFileSync(LICENSE_FILE, "utf-8").trim();
  return JSON.parse(Buffer.from(text.split(".")[0], "base64url").toString("utf-8")) as ReturnType<typeof licensePayload>;
}

async function open(page: Page, path: string, testid: string): Promise<void> {
  await page.goto(`/#${path}`);
  await expect(page.getByTestId(testid)).toBeVisible();
}

test("self › license footer and upload", async ({ page }) => {
  await uiLogin(page, OWNER);
  // 沒有授權：試用中（14 天），頂端色帶與授權頁都說明試用
  await open(page, "/company/license", "page-license");
  await expect(page.getByTestId("license-state")).toContainText("試用");
  await expect(page.getByTestId("read-only-band")).toContainText("試用");
  await expect(page.getByTestId("license-footer")).toHaveCount(0);

  // 上傳授權後，每一頁的頁尾都顯示授權給誰
  await page.getByTestId("license-file").setInputFiles({ name: "erpcrm.license", mimeType: "text/plain", buffer: readFileSync(LICENSE_FILE) });
  await page.getByTestId("license-upload-submit").click();
  await expect(page.getByTestId("license-done")).toBeVisible();
  const p = licensePayload();
  const footer = `授權給：${p.licensee_name}（統一編號 ${p.licensee_tax_id}），${p.plan}，有效至 ${p.expires_at}`;
  await expect(page.getByTestId("license-footer-text")).toHaveText(footer);
  for (const [path, testid] of [["/", "page-production-home"], ["/company/members", "page-members"], ["/company/audit", "page-audit"]]) {
    await open(page, path, testid);
    await expect(page.getByTestId("license-footer")).toHaveText(footer);
  }
});

test("self › diagnostics preview", async ({ page, request }) => {
  await uiLogin(page, OWNER);
  // 一位有 email 的測試客戶：診斷包裡不能出現
  const api = new ProdApi(request, BASE);
  const session = await api.login(OWNER);
  const company = session.companies[0].id;
  const email = uniqueEmail("diag-customer");
  await api.ok("POST", "/api/v1/crm/customers", { name: uniqueName("診斷客戶"), email }, { company });

  await open(page, "/company/license", "page-license");
  const panel = page.getByTestId("diagnostics-panel");
  await expect(panel.getByTestId("diagnostics-files")).toBeVisible();
  await expect(panel.getByTestId("diagnostics-files").locator("li")).not.toHaveCount(0);
  await expect(panel.getByTestId("diagnostics-generate")).toBeDisabled();
  await panel.getByTestId("diagnostics-ack").check();
  const [file] = await Promise.all([page.waitForEvent("download"), panel.getByTestId("diagnostics-generate").click()]);
  const entries = unzip(await downloaded(file));
  expect(entries.size).toBeGreaterThan(0);
  for (const [name, content] of entries) {
    expect(content.toString("utf-8"), `${name} 不能含測試客戶的 email`).not.toContain(email);
  }
});
