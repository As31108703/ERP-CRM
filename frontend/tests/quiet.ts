import { AsyncLocalStorage } from "node:async_hooks";
import { flushPromises } from "@vue/test-utils";

/**
 * 測試裡「等畫面跟上」的共用做法：不是固定等幾輪（機器負載高時一輪可能來不及），而是等到
 * 畫面連續幾輪沒變、沒有進行中的請求與換頁，而且安靜了一小段時間（延遲載入的元件不經過請求）。
 * 不推進計時器：防抖照真實時間，要等防抖後的請求請用條件等待（`waitFor`）。
 *
 * 計數依「世代」：每個測試開始時（`tests/setup.ts`）換一個世代、計數歸零。上一個測試留下、
 * 之後才結束的請求只會減自己世代的數，不會把這個測試的計數減成負的（負數會讓真的還在跑的
 * 請求被當成已結束）。同一個測試裡重設 `stubApi` 不歸零，前一組還沒讀完的回應照樣算忙。
 *
 * 換頁與請求的關係：換頁（`navigate`）期間送出的請求記在那次換頁名下（依非同步脈絡追蹤）。
 * 測試卡住某個請求時，只有「自己還有請求沒完成」的換頁可能是卡在那個請求後面，才不算忙；
 * 沒有請求、只在等延遲載入元件之類的換頁照樣要等到完成。
 */
export const busy = {
  /** 目前的世代（每個測試一個）。 */
  gen: 0,
  /** `stubApi` 收到、前端還沒讀完回應的請求數。 */
  inflight: 0,
  /** 其中測試故意卡住、還沒放行的請求數（見 `hold`）。 */
  held: 0,
  /** 還沒完成的換頁（路由守衛與延遲載入的頁面元件）。 */
  navigating: 0,
};

/** 一次還沒完成的換頁，與它名下還沒讀完回應的請求數。 */
type Navigation = { requests: number };

/** 這個世代還沒完成的換頁。 */
const navigations = new Set<Navigation>();
/** 目前的非同步脈絡屬於哪次換頁（換頁的路由守衛、延遲載入與它們送出的請求）。 */
const navContext = new AsyncLocalStorage<Navigation>();
/** 還沒讀完回應的請求名稱（例如 `GET /api/x`），等太久時印出來。 */
const pending = new Map<number, string>();
let nextId = 0;

/** 新測試開始：換世代並把計數歸零。 */
export function resetBusy(): void {
  busy.gen += 1;
  busy.inflight = 0;
  busy.held = 0;
  busy.navigating = 0;
  navigations.clear();
  pending.clear();
}

/**
 * 開始一件「忙」的事（`inflight`、`navigating` 或 `held`），回傳只在同一世代才減一、最少到零的
 * 結束函式。`inflight` 可帶請求名稱（等太久時印出），並記在目前這次換頁名下。
 */
export function track(key: "inflight" | "navigating" | "held", label?: string): () => void {
  const gen = busy.gen;
  busy[key] += 1;
  const id = nextId++;
  const nav = key === "inflight" ? navContext.getStore() : undefined;
  if (key === "inflight") pending.set(id, label ?? "（未命名的請求）");
  if (nav) nav.requests += 1;
  let open = true;
  return () => {
    if (open && gen === busy.gen) {
      busy[key] = Math.max(0, busy[key] - 1);
      pending.delete(id);
    }
    if (open && nav) nav.requests -= 1;
    open = false;
  };
}

/** 換頁（`router.push`／`replace`）：完成前算「還在忙」，期間送出的請求記在這次換頁名下。 */
export function navigate<T>(run: () => Promise<T>): Promise<T> {
  const done = track("navigating");
  const nav: Navigation = { requests: 0 };
  navigations.add(nav);
  const finish = () => {
    navigations.delete(nav);
    done();
  };
  return navContext.run(nav, run).finally(finish);
}

/**
 * 標記測試故意卡住的回應（例如要看「讀取中」或測慢回應被後來的結果蓋過）：在放行前，這個請求
 * 不算「還在忙」，`quiet()` 不必等它。放行後它的回應照一般請求等到讀完。
 */
export function hold<T>(gate: Promise<T>): Promise<T> {
  const done = track("held");
  void gate.then(done, done);
  return gate;
}

/** 量時間用的時鐘：先抓住原本的 `performance.now`，測試把 `Date.now` 固定住時也照樣走。 */
const clock = performance.now.bind(performance);

/** 等待上限（毫秒）：機器很忙時也夠讓畫面跟上，又不會讓真正卡住的測試拖太久。 */
const LIMIT_MS = 4000;
/** 什麼事都沒發生多久才算安靜（毫秒）。 */
const QUIET_MS = 15;

/**
 * 還有沒被標記為故意卡住的請求，或有換頁在進行。只剩故意卡住的請求時（`inflight <= held`），
 * 自己還有請求沒完成的換頁就是卡在那些請求後面，不算忙。
 * 換頁等的是在它的脈絡之外送出的卡住請求（例如守衛等一個共用的 promise）時，它名下沒有請求，
 * 會一直算忙到上限並印出提醒；請改在換頁裡送出那個請求，或對換頁本身呼叫 `hold()`。
 */
function working(): boolean {
  if (busy.inflight > busy.held) return true;
  for (const nav of navigations) if (busy.held === 0 || nav.requests === 0) return true;
  return false;
}

/** 等太久時的提醒：哪些請求的回應還沒讀完、還有幾個換頁沒完成。 */
function warnLimit(): void {
  const parts = [];
  if (pending.size) parts.push(`回應還沒讀完：${[...pending.values()].join("、")}`);
  if (busy.held) parts.push(`故意卡住 ${busy.held} 個`);
  if (navigations.size) parts.push(`換頁沒完成 ${navigations.size} 個`);
  if (!parts.length) parts.push("畫面一直在變");
  console.warn(`quiet() 等了 ${LIMIT_MS} ms 還沒安靜（${parts.join("；")}）`);
}

export async function quiet(): Promise<void> {
  const deadline = clock() + LIMIT_MS;
  let last = "";
  let still = 0;
  let quietSince = clock();
  for (let round = 0; clock() < deadline; round++) {
    await flushPromises();
    await new Promise((r) => setTimeout(r, 0));
    const html = document.body.innerHTML;
    const active = working();
    if (html !== last || active) quietSince = clock();
    still = html === last ? still + 1 : 0;
    last = html;
    // 只剩故意卡住的請求（以及卡在它後面的換頁）時 `working()` 是 false，同樣由這條結束
    if (round >= 3 && still >= 3 && clock() - quietSince >= QUIET_MS) return;
  }
  warnLimit();
}
