import { flushPromises } from "@vue/test-utils";

/**
 * 測試裡「等畫面跟上」的共用做法：不是固定等幾輪（機器負載高時一輪可能來不及），而是等到
 * 畫面連續幾輪沒變、沒有進行中的請求與換頁，而且安靜了一小段時間（延遲載入的元件不經過請求）。
 * 不推進計時器：防抖照真實時間，要等防抖後的請求請用條件等待（`waitFor`）。
 *
 * 計數依「世代」：每個測試開始時（`tests/setup.ts`）換一個世代、計數歸零。上一個測試留下、
 * 之後才結束的請求只會減自己世代的數，不會把這個測試的計數減成負的（負數會讓真的還在跑的
 * 請求被當成已結束）。同一個測試裡重設 `stubApi` 不歸零，前一組還沒讀完的回應照樣算忙。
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

/** 新測試開始：換世代並把計數歸零。 */
export function resetBusy(): void {
  busy.gen += 1;
  busy.inflight = 0;
  busy.held = 0;
  busy.navigating = 0;
}

/** 開始一件「忙」的事（`inflight` 或 `navigating`），回傳只在同一世代才減一、最少到零的結束函式。 */
export function track(key: "inflight" | "navigating" | "held"): () => void {
  const gen = busy.gen;
  busy[key] += 1;
  let open = true;
  return () => {
    if (open && gen === busy.gen) busy[key] = Math.max(0, busy[key] - 1);
    open = false;
  };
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

/** 還有沒被標記為故意卡住的請求或換頁在進行。 */
function working(): boolean {
  return busy.inflight > busy.held || (busy.navigating > 0 && busy.held === 0);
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
    if (round >= 3 && still >= 3 && clock() - quietSince >= QUIET_MS) return;
    // 只剩故意卡住的請求（以及卡在它後面的換頁）時，畫面多輪不變也算跟上
    if (round >= 3 && still >= 40 && busy.held > 0 && busy.inflight <= busy.held) return;
  }
  if (process.env.QUIET_DEBUG) console.warn(`quiet() hit the ${LIMIT_MS} ms limit`, JSON.stringify(busy));
}
