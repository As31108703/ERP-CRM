import { afterEach, describe, expect, it, vi } from "vitest";
import { hold, navigate, quiet, track } from "./quiet";

afterEach(() => vi.restoreAllMocks());

/** 一個由測試自己放行的 promise。 */
function gate(): { promise: Promise<void>; release: () => void } {
  let release = () => {};
  const promise = new Promise<void>((r) => (release = r));
  return { promise, release };
}

describe("quiet()", () => {
  it("does not wait for a navigation that is stuck behind a held request", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const g = gate();
    const held = hold(g.promise);
    let navigated = false;
    const nav = navigate(async () => {
      const done = track("inflight", "GET /api/held");
      await held;
      done();
      navigated = true;
    });
    const started = performance.now();
    await quiet();
    expect(navigated).toBe(false);
    expect(performance.now() - started).toBeLessThan(2000);
    expect(warn).not.toHaveBeenCalled();
    g.release();
    await nav;
  });

  it("still waits for a navigation without requests while another request is held", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const g = gate();
    void hold(g.promise);
    let navigated = false;
    // 例如延遲載入的頁面元件：沒有請求，只是要一段時間
    const nav = navigate(async () => {
      await new Promise((r) => setTimeout(r, 300));
      navigated = true;
    });
    await quiet();
    expect(navigated).toBe(true);
    expect(warn).not.toHaveBeenCalled();
    g.release();
    await nav;
  });

  it("warns with the pending request when it hits the time limit", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const done = track("inflight", "GET /api/leaked");
    await quiet();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0][0])).toContain("GET /api/leaked");
    done();
  }, 10_000);

  it("stays silent when everything settles", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const done = track("inflight", "GET /api/quick");
    setTimeout(done, 20);
    await quiet();
    expect(warn).not.toHaveBeenCalled();
  });
});
