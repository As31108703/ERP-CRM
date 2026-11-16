import { flushPromises } from "@vue/test-utils";

/**
 * 測試裡「等畫面跟上」的共用做法：不是固定等幾輪（機器負載高時一輪可能來不及），而是等到
 * 畫面連續幾輪沒變、沒有進行中的請求與換頁，而且安靜了一小段時間（延遲載入的元件不經過請求）。
 * 不推進計時器：防抖照真實時間，要等防抖後的請求請用條件等待（`waitFor`）。
 */
export const busy = {
  /** `stubApi` 收到、前端還沒讀完回應的請求。 */
  requests: new Set<object>(),
  /** 還沒完成的換頁（路由守衛與延遲載入的頁面元件）。 */
  navigations: new Set<object>(),
};

/**
 * 每個測試開始時換一組新的集合：上一個測試的畫面還在背景收尾時，它的請求與換頁完成後只會從
 * 舊的集合移除，不會把這個測試的計數扣成錯的（用計數器時會被扣成 0，以為已經沒事）。
 */
export function resetBusy(kind: "requests" | "navigations"): Set<object> {
  busy[kind] = new Set<object>();
  return busy[kind];
}

/** 換頁（含 RouterLink 與頁面自己呼叫的 push／replace）期間算「還在忙」。 */
export function trackNavigation(router: { push: (...args: never[]) => Promise<unknown>; replace: (...args: never[]) => Promise<unknown> }): void {
  const pending = resetBusy("navigations");
  for (const method of ["push", "replace"] as const) {
    const go = (router[method] as (...args: unknown[]) => Promise<unknown>).bind(router);
    (router as Record<string, unknown>)[method] = (...args: unknown[]) => {
      const token = {};
      pending.add(token);
      return go(...args).finally(() => pending.delete(token));
    };
  }
}

/** 等待上限（毫秒）：機器很忙時也夠讓畫面跟上，又不會讓真正卡住的測試拖太久。 */
const LIMIT_MS = 4000;
/** 什麼事都沒發生多久才算安靜（毫秒）。 */
const QUIET_MS = 15;
/** 連續幾輪什麼事都沒發生才算安靜。 */
const STILL_ROUNDS = 5;

/** 用 `performance.now()` 計時：有些測試把 `Date` 固定住（假時鐘），不能拿來算等待上限。 */
export async function quiet(): Promise<void> {
  const deadline = performance.now() + LIMIT_MS;
  let last = "";
  let still = 0;
  let quietSince = performance.now();
  for (let round = 0; performance.now() < deadline; round++) {
    await flushPromises();
    await new Promise((r) => setTimeout(r, 0));
    const html = document.body.innerHTML;
    const idle = html === last && busy.requests.size === 0 && busy.navigations.size === 0;
    if (!idle) quietSince = performance.now();
    // 連續幾輪「畫面沒變、沒有請求與換頁」才算；有事情進行中的輪數不算
    still = idle ? still + 1 : 0;
    last = html;
    // 故意不回應的請求要用 `hold()` 標記，不算進行中；其他請求一律等到回應讀完（或到上限）
    if (round >= 3 && still >= STILL_ROUNDS && performance.now() - quietSince >= QUIET_MS) return;
  }
}
