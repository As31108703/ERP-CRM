/**
 * 信件中的一次性連結（驗證信箱、重設密碼、接受公司或事務所的邀請）格式為 `<網址>/verify#token=…`：
 * 權杖放在網址片段，瀏覽器不會把它送到伺服器或寫進 Referer。
 *
 * 前端用 hash 路由，所以在建立路由之前（main.ts）先把權杖取出、只存在記憶體，
 * 再以 `history.replaceState` 把網址換成 `/#/verify`，權杖不會留在網址列與瀏覽紀錄中。
 */

/** 信件連結的路徑 → 前端路由名稱（同名）。 */
export const LINK_ROUTES = ["verify", "reset-password", "accept-invite", "accept-firm-invite"] as const;
export type LinkRoute = (typeof LINK_ROUTES)[number];

const TOKEN_PATTERN = /^[A-Za-z0-9_-]{16,256}$/;

const held = new Map<LinkRoute, string>();

/**
 * 從目前網址取出連結權杖並清掉網址中的權杖。網址不是信件連結時不做任何事，回傳 null；
 * 是信件連結時回傳前端路由（權杖格式不對時仍導到該頁，由頁面說明連結已失效）。
 */
export function captureLinkToken(loc: Location = window.location, hist: History = window.history): LinkRoute | null {
  const path = loc.pathname.replace(/\/+$/, "");
  const route = LINK_ROUTES.find((r) => path === `/${r}` || path.endsWith(`/${r}`));
  if (!route) return null;
  const params = new URLSearchParams(loc.hash.replace(/^#/, ""));
  const token = params.get("token") ?? "";
  if (TOKEN_PATTERN.test(token)) held.set(route, token);
  const prefix = path.slice(0, path.length - route.length - 1);
  hist.replaceState(null, "", `${prefix}/#/${route}`);
  return route;
}

/** 頁面讀取權杖；成功使用前保留（例如接受邀請時先去登入再回來）。 */
export function peekLinkToken(route: LinkRoute): string | null {
  return held.get(route) ?? null;
}

/** 權杖已使用或確定失效時清除。 */
export function clearLinkToken(route: LinkRoute): void {
  held.delete(route);
}

/** 測試用：直接放入權杖。 */
export function holdLinkToken(route: LinkRoute, token: string): void {
  held.set(route, token);
}
