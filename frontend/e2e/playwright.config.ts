import { fileURLToPath } from "node:url";
import { defineConfig, devices } from "@playwright/test";

const here = fileURLToPath(new URL(".", import.meta.url));

/**
 * 端對端煙霧測試：對 `docker compose up -d --build` 起來的完整系統執行。
 * 預設網址為 http://localhost:8080；8080 被占用而改用其他連接埠時，以 E2E_BASE_URL 指定。
 * 每個測試使用全新的瀏覽器 context，因此各自取得新的 session 與工作區。
 *
 * 兩個專案：
 * - `chromium`：模擬模式（E2E_BASE_URL），`production*.spec.ts` 以外的全部測試；
 * - `production`：正式模式（E2E_PROD_BASE_URL，沒有預設值），`production*.spec.ts`
 *   （地基的 `production.spec.ts`、進銷存情境一 `production-retail.spec.ts`、製造情境二
 *   `production-manufacturing.spec.ts`、會計情境 `production-accounting.spec.ts`、年結
 *   `production-accounting-year.spec.ts` 與電子發票情境 `production-einvoice.spec.ts`；後者另需
 *   綠界測試替身與 E2E_ECPAY_STUB_URL，沒設時略過），
 *   需要 `docker-compose.production.yaml` 起來的 frontend-prod、backend-prod、worker-prod 與 Mailpit
 *   （Mailpit API 以 E2E_MAILPIT_URL 指定，沒有預設值）。
 *   正式模式的測試會寫入目標資料庫，所以先跑 setup 專案 `production-target`（`production.target.ts`）：
 *   兩個網址都要明確設定、目標是正式模式且 worker 在跑、Mailpit 有回應，否則整個 `production`
 *   專案不執行。`--project chromium` 不會觸發它。
 *   只跑一邊時加 `--project chromium` 或 `--project production`。
 * - `selfhosted`：自架版（E2E_SELF_BASE_URL，沒有預設值），`selfhosted*.spec.ts`。子專案 6 的
 *   `production-launch.spec.ts` 與 `selfhosted.spec.ts` 需要 `scripts/e2e_launch.sh up` 起來的專用環境
 *   （主機上的後端、背景工作程序與前端，全新的資料庫與自己的 Mailpit），載入它產生的 e2e.env 再執行。
 */
export default defineConfig({
  testDir: here,
  testMatch: "**/*.spec.ts",
  outputDir: fileURLToPath(new URL("../test-results", import.meta.url)),
  timeout: 90_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://localhost:8080",
    locale: "zh-TW",
    timezoneId: "Asia/Taipei",
    acceptDownloads: true,
    trace: "retain-on-failure",
  },
  projects: [
    { name: "chromium", testIgnore: ["**/production*.spec.ts", "**/selfhosted*.spec.ts"], use: { ...devices["Desktop Chrome"] } },
    // 只檢查、不寫入：正式模式的目標要明確指定而且已就緒（見 production.target.ts）
    { name: "production-target", testMatch: /production\.target\.ts$/ },
    {
      name: "production",
      testMatch: "**/production*.spec.ts",
      dependencies: ["production-target"],
      // 沒有預設值：未設定時 production-target 會先失敗
      use: { ...devices["Desktop Chrome"], baseURL: process.env.E2E_PROD_BASE_URL },
    },
    // 自架版（子專案 6）：E2E_SELF_BASE_URL 沒有預設值，沒設定時檔案內的測試略過
    {
      name: "selfhosted",
      testMatch: "**/selfhosted*.spec.ts",
      use: { ...devices["Desktop Chrome"], baseURL: process.env.E2E_SELF_BASE_URL },
    },
  ],
});
