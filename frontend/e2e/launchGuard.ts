/**
 * 子專案 6 端對端情境的目標檢查（純函式，不依賴 Playwright，vitest 直接測：tests/e2eLaunchGuard.spec.ts）。
 *
 * 這些情境會註冊帳號、建公司、匯入、停止訂閱與刪除個資，只能對 `scripts/e2e_launch.sh up` 建立的
 * 專用環境執行。你平常使用的環境佔用的埠一律拒絕：模擬模式 18080、正式模式 18081、自架版 18082、
 * Mailpit 8025。
 */

export type Env = Record<string, string | undefined>;

/** 你平常使用的 docker compose 環境：前端（模擬、正式、自架版）。 */
export const RESERVED_APP_PORTS: ReadonlySet<string> = new Set(["18080", "18081", "18082"]);
/** 你平常使用的 Mailpit。 */
export const RESERVED_MAIL_PORTS: ReadonlySet<string> = new Set(["8025"]);

function effectivePort(url: URL): string {
  if (url.port) return url.port;
  return url.protocol === "https:" ? "443" : "80";
}

function parse(name: string, value: string): URL | string {
  try {
    return new URL(value);
  } catch {
    return `${name} 不是有效的網址：${value}`;
  }
}

const MISSING =
  "子專案 6 的情境需要專用的 e2e 環境（scripts/e2e_launch.sh up 後載入它產生的 e2e.env）：" +
  "E2E_PROD_BASE_URL、E2E_PLATFORM_BASE_URL、E2E_MAILPIT_URL、E2E_PROD_CLI、E2E_PROD_TOOL";

/** 雲端版情境：缺變數或指向平常使用的環境時回傳略過的原因，可以執行時回傳 null。 */
export function launchTargetProblem(env: Env): string | null {
  const prod = env.E2E_PROD_BASE_URL?.trim() ?? "";
  const platform = env.E2E_PLATFORM_BASE_URL?.trim() ?? "";
  const mailpit = env.E2E_MAILPIT_URL?.trim() ?? "";
  if (!prod || !platform || !mailpit || !env.E2E_PROD_CLI?.trim() || !env.E2E_PROD_TOOL?.trim()) return MISSING;
  const urls: [string, URL | string][] = [
    ["E2E_PROD_BASE_URL", parse("E2E_PROD_BASE_URL", prod)],
    ["E2E_PLATFORM_BASE_URL", parse("E2E_PLATFORM_BASE_URL", platform)],
    ["E2E_MAILPIT_URL", parse("E2E_MAILPIT_URL", mailpit)],
  ];
  for (const [, u] of urls) if (typeof u === "string") return u;
  const [prodUrl, platformUrl, mailUrl] = urls.map(([, u]) => u as URL);
  for (const [name, u] of [["E2E_PROD_BASE_URL", prodUrl], ["E2E_PLATFORM_BASE_URL", platformUrl]] as const) {
    const port = effectivePort(u);
    if (RESERVED_APP_PORTS.has(port)) return `${name} 不能指向 ${port}（你平常使用的 docker compose 環境）`;
  }
  const mailPort = effectivePort(mailUrl);
  if (RESERVED_MAIL_PORTS.has(mailPort)) return `E2E_MAILPIT_URL 不能指向 ${mailPort}（你平常使用的 Mailpit）`;
  // 平台後台與一般使用者是同一個前端（只差網域），埠不同代表兩個變數指到不同的環境
  if (effectivePort(prodUrl) !== effectivePort(platformUrl)) {
    return "E2E_PROD_BASE_URL 與 E2E_PLATFORM_BASE_URL 必須是同一個前端（同一個埠）";
  }
  return null;
}

/** 自架版情境：同樣拒絕平常使用的環境的埠。 */
export function selfHostedTargetProblem(env: Env): string | null {
  const base = env.E2E_SELF_BASE_URL?.trim() ?? "";
  if (!base || !env.E2E_SELF_OWNER_EMAIL?.trim() || !env.E2E_SELF_OWNER_PASSWORD || !env.E2E_SELF_LICENSE_FILE?.trim()) {
    return "自架版的端對端測試需要 scripts/e2e_launch.sh up 產生的 e2e.env（E2E_SELF_BASE_URL、E2E_SELF_OWNER_EMAIL、E2E_SELF_OWNER_PASSWORD、E2E_SELF_LICENSE_FILE）";
  }
  const u = parse("E2E_SELF_BASE_URL", base);
  if (typeof u === "string") return u;
  const port = effectivePort(u);
  if (RESERVED_APP_PORTS.has(port)) return `E2E_SELF_BASE_URL 不能指向 ${port}（你平常使用的 docker compose 環境）`;
  return null;
}
