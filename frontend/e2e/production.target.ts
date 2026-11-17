import { expect, test, type APIRequestContext, type APIResponse } from "@playwright/test";

/**
 * 正式模式 e2e 的目標檢查（Playwright setup 專案 `production-target`，`production` 專案依賴它）。
 *
 * 正式模式的測試會大量寫入（註冊帳號、建公司、過帳、結帳、標記 401 已申報），目標必須由執行者
 * 明確指定，沒有預設值。這裡只讀不寫，任何一項不符就失敗，`production` 專案的測試全部不會執行：
 *
 * - `E2E_PROD_BASE_URL` 與 `E2E_MAILPIT_URL` 都要明確設定；
 * - `GET {E2E_PROD_BASE_URL}/api/health` 是正式模式（`mode === "production"`），而且 worker 在跑
 *   （`worker_ok === true`）；
 * - `GET {E2E_MAILPIT_URL}/api/v1/info` 成功。
 */

const MISSING =
  "正式模式 e2e 會在目標資料庫寫入測試資料，請明確設定 E2E_PROD_BASE_URL 與 E2E_MAILPIT_URL" +
  "（docker compose 的正式模式為 http://localhost:18081 與 http://localhost:8025；" +
  "對自己日常使用的環境執行前請先確認）";

/** 只讀的 GET；連不上時說明是哪個網址。 */
async function probe(request: APIRequestContext, url: string): Promise<APIResponse> {
  try {
    return await request.get(url, { timeout: 10_000 });
  } catch (err) {
    throw new Error(`連不上 ${url}：${err instanceof Error ? err.message.split("\n")[0] : String(err)}`);
  }
}

test("production e2e target is explicit and ready", async ({ request }) => {
  const base = process.env.E2E_PROD_BASE_URL?.trim();
  const mailpit = process.env.E2E_MAILPIT_URL?.trim();
  if (!base || !mailpit) {
    throw new Error(`${MISSING}。目前：E2E_PROD_BASE_URL=${base || "（未設定）"}、E2E_MAILPIT_URL=${mailpit || "（未設定）"}`);
  }

  const health = await probe(request, `${base}/api/health`);
  expect(health.ok(), `${base}/api/health 回 ${health.status()}`).toBe(true);
  const body = (await health.json()) as { mode?: string; worker_ok?: boolean };
  expect(body.mode, `${base} 不是正式模式（/api/health 的 mode 是 ${String(body.mode)}）`).toBe("production");
  expect(body.worker_ok, `${base} 的 worker 沒有在跑（/api/health 的 worker_ok 不是 true）`).toBe(true);

  const info = await probe(request, `${mailpit}/api/v1/info`);
  expect(info.ok(), `Mailpit API ${mailpit}/api/v1/info 回 ${info.status()}`).toBe(true);
});
