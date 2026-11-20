import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi, waitFor } from "./authHarness";
import { json } from "./overviewHarness";
import { roleView } from "./prodHarness";
import "../src/modules/license/production/LicensePage.vue";

beforeEach(() => {
  resetClient();
  // 下載用的物件網址（jsdom 沒有實作）
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() }));
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const SELF_HOSTED = { ...PROD_HEALTH, deployment: "self_hosted" };
const FOOTER = "授權給：好客商行（統一編號 12345675）（後端），標準方案，有效至 2027-12-31";
const GRACE = "授權已過期，14 天後轉為唯讀";
const SKEW = "伺服器時間異常：比先前記錄的時間早，已依先前記錄的時間判斷授權期限（後端）";
const EXPLAIN = "診斷包只有版本…系統不會自動把診斷包傳給我們，需要時請自行寄給客服。（後端）";

function license(over: Record<string, unknown> = {}) {
  return {
    state: "valid",
    state_label: "有效（後端）",
    licensee_name: "好客商行",
    licensee_tax_id: "12345675",
    plan: "標準方案",
    expires_at: "2027-12-31",
    updates_until: "2027-12-31",
    days_left: 400,
    clock_skew: false,
    message: "",
    footer: FOOTER,
    remind: true,
    ...over,
  };
}

function limits(over: Record<string, unknown> = {}) {
  return { write_allowed: true, read_only_reason: null, message: null, days_left: null, plan_name: null, warnings: [], seats: { used: 1, limit: null }, ...over };
}

function ownerView() {
  const v = roleView("owner");
  return { ...v, permissions: [...v.permissions, "license:manage", "company:export", "privacy:manage"] };
}

function stub(lic: unknown, extra: Record<string, unknown> = {}, view: unknown = ownerView(), lim: unknown = limits()) {
  return stubApi({
    "/api/health": SELF_HOSTED,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": view,
    "/api/v1/limits": lim,
    "/api/v1/license": lic,
    ...extra,
  });
}

describe("license", () => {
  it("footer sentence on every page", async () => {
    const fetchMock = stub(license());
    const { wrapper, router } = await mountApp("/overview");
    expect(wrapper.get("[data-testid=license-footer]").text()).toBe(FOOTER);
    await router.push("/company");
    await settle();
    expect(wrapper.get("[data-testid=license-footer]").text()).toBe(FOOTER);
    await router.push("/company/members");
    await settle();
    expect(wrapper.get("[data-testid=license-footer]").text()).toBe(FOOTER);
    expect(callsTo(fetchMock, "/api/v1/license", "GET").length).toBeGreaterThanOrEqual(1);
    // 有效期間沒有頂端的授權提示；選單有「系統授權」
    expect(wrapper.find("[data-testid=license-band]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=license-nav]").exists()).toBe(true);
  });

  it("cloud has no license footer, page or nav", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": ownerView(),
      "/api/v1/limits": limits(),
    });
    const { wrapper, router } = await mountApp("/overview");
    expect(wrapper.find("[data-testid=license-footer]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=license-nav]").exists()).toBe(false);
    expect(callsTo(fetchMock, "/api/v1/license", "GET")).toHaveLength(0);
    await router.push("/company/license");
    await settle();
    expect(router.currentRoute.value.path).not.toBe("/company/license");
  });

  it("grace banner red", async () => {
    // 寬限期：每個人（包括業務）都看到紅色提示；唯讀色帶不重複同一句
    const sales = roleView("sales");
    stub(license({ state: "grace", state_label: "已過期（寬限期）（後端）", days_left: 14, message: GRACE, remind: false }), {}, sales, limits({ message: GRACE }));
    const { wrapper } = await mountApp("/overview");
    const band = wrapper.get("[data-testid=license-band]");
    expect(band.classes()).toContain("lband--danger");
    expect(band.get("[data-testid=license-band-message]").text()).toBe(GRACE);
    expect(wrapper.find("[data-testid=read-only-message]").exists()).toBe(false);
    // 業務沒有「前往系統授權」
    expect(band.find("[data-testid=license-band-link]").exists()).toBe(false);
  });

  it("warning days left only for owner and accountant", async () => {
    const warn = "授權還有 20 天到期（有效至 2027-12-31），請老闆聯絡我們續約並上傳新的授權檔";
    stub(license({ state: "warning", days_left: 20, message: warn, remind: false }), {}, roleView("sales"), limits({ message: warn }));
    let { wrapper } = await mountApp("/overview");
    expect(wrapper.find("[data-testid=license-band]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=read-only-message]").exists()).toBe(false);
    wrapper.unmount();

    resetClient();
    stub(license({ state: "warning", days_left: 20, message: warn, remind: true }), {}, ownerView(), limits({ message: warn }));
    ({ wrapper } = await mountApp("/overview"));
    const band = wrapper.get("[data-testid=license-band]");
    expect(band.classes()).toContain("lband--warn");
    expect(band.get("[data-testid=license-band-message]").text()).toBe(warn);
    expect(band.get("[data-testid=license-band-link]").attributes("href")).toBe("/company/license");
  });

  it("expired read-only band links owner to the license page", async () => {
    const locked = "授權已過期，目前只能查詢與匯出（後端）";
    const expired = license({ state: "expired", state_label: "已過期（後端）", days_left: 0, message: "", remind: false });
    const lim = limits({ write_allowed: false, read_only_reason: "license_expired", message: locked });
    stub(expired, {}, ownerView(), lim);
    let { wrapper, router } = await mountApp("/overview");
    // 授權色帶不再顯示；唯讀色帶帶著「前往系統授權」
    expect(wrapper.find("[data-testid=license-band]").exists()).toBe(false);
    const band = wrapper.get("[data-testid=read-only-band]");
    expect(band.get("[data-testid=read-only-license]").attributes("href")).toBe("/company/license");
    expect(band.get("[data-testid=read-only-license]").text()).toBe("前往系統授權");
    // 已經在系統授權頁時不顯示
    await router.push("/company/license");
    await settle();
    expect(wrapper.find("[data-testid=read-only-license]").exists()).toBe(false);
    wrapper.unmount();

    // 業務沒有 license:manage：不顯示
    resetClient();
    stub(expired, {}, roleView("sales"), lim);
    ({ wrapper, router } = await mountApp("/overview"));
    expect(wrapper.get("[data-testid=read-only-band]").find("[data-testid=read-only-license]").exists()).toBe(false);
  });

  it("limits notice waits for the license and falls back when it fails", async () => {
    const warn = "授權還有 20 天到期（有效至 2027-12-31），請老闆聯絡我們續約並上傳新的授權檔";
    let release: (r: Response) => void = () => {};
    const fetchMock = stub(() => new Promise<Response>((resolve) => (release = resolve)), {}, roleView("sales"), limits({ message: warn }));
    const router = (await import("../src/router")).createAppRouter((await import("vue-router")).createMemoryHistory());
    const { mount } = await import("@vue/test-utils");
    const App = (await import("../src/App.vue")).default;
    const wrapper = mount(App, { global: { plugins: [router] }, attachTo: document.body });
    await router.push("/overview");
    const { useLimitsStore } = await import("../src/stores/limits");
    // /license 一直沒回應時 settle 不會安靜下來：自己等到 /limits 讀到、/license 已送出
    for (let i = 0; i < 200 && !(useLimitsStore().data !== null && callsTo(fetchMock, "/api/v1/license", "GET").length === 1); i++) {
      await new Promise((r) => setTimeout(r, 10));
    }
    await new Promise((r) => setTimeout(r, 20));
    expect(useLimitsStore().data).not.toBeNull();
    // /license 還沒回應：業務不會先看到剩餘天數
    expect(wrapper.find("[data-testid=read-only-message]").exists()).toBe(false);
    // /license 讀取失敗：照舊顯示 /limits 的提示
    release(json(500, { error: { code: "internal", message: "伺服器錯誤" } }));
    await waitFor(() => wrapper.find("[data-testid=read-only-message]").exists());
    expect(wrapper.get("[data-testid=read-only-message]").text()).toBe(warn);
    expect(wrapper.find("[data-testid=license-band]").exists()).toBe(false);
    wrapper.unmount();
  });

  it("diagnostics preview retry resets the acknowledgement", async () => {
    let fail = true;
    stub(license(), {
      "/api/v1/ops/diagnostics/preview": () =>
        fail ? json(503, { error: { code: "unavailable", message: "暫時讀不到（後端）" } }) : json(200, { explain: EXPLAIN, files: [{ name: "version.json", summary: "版本（後端）" }] }),
    });
    const { wrapper } = await mountApp("/company/license");
    expect(wrapper.get("[data-testid=diagnostics-load-error]").text()).toBe("暫時讀不到（後端）");
    fail = false;
    await wrapper.get("[data-testid=diagnostics-reload]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=diagnostics-load-error]").exists()).toBe(false);
    await wrapper.get("[data-testid=diagnostics-ack]").setValue(true);
    expect(wrapper.get("[data-testid=diagnostics-generate]").attributes("disabled")).toBeUndefined();
    // 重新讀取預覽：要重新勾選
    await wrapper.get("[data-testid=diagnostics-reload]").trigger("click");
    await settle();
    expect((wrapper.get("[data-testid=diagnostics-ack]").element as HTMLInputElement).checked).toBe(false);
    expect(wrapper.get("[data-testid=diagnostics-generate]").attributes("disabled")).toBeDefined();
    // 已經有預覽、重新讀取失敗：只有錯誤列的「重新讀取」一個按鈕
    fail = true;
    await wrapper.get("[data-testid=diagnostics-reload]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=diagnostics-load-error]").text()).toBe("暫時讀不到（後端）");
    expect(wrapper.findAll("[data-testid=diagnostics-reload]")).toHaveLength(1);
  });

  it("clock skew warning", async () => {
    stub(license({ clock_skew: true, message: SKEW }), { "/api/v1/ops/diagnostics/preview": { explain: EXPLAIN, files: [] } });
    const { wrapper } = await mountApp("/company/license");
    const page = wrapper.get("[data-testid=page-license]");
    expect(page.get("[data-testid=license-footer-text]").text()).toBe(FOOTER);
    expect(page.get("[data-testid=license-state]").text()).toBe("有效（後端）");
    expect(page.get("[data-testid=license-days]").text()).toBe("剩餘 400 天");
    const skew = page.get("[data-testid=license-clock-skew]");
    expect(skew.text()).toBe(SKEW);
    expect(skew.attributes("role")).toBe("alert");
  });

  it("upload reads the file as text", async () => {
    const LIC = "-----BEGIN ERPCRM LICENSE-----\nabc\n-----END ERPCRM LICENSE-----\n";
    const fetchMock = stub(license(), {
      "/api/v1/ops/diagnostics/preview": { explain: EXPLAIN, files: [] },
      "POST /api/v1/license/upload": () => json(422, { error: { code: "license_invalid", message: "授權檔無法驗證（後端）" } }),
    });
    const { wrapper } = await mountApp("/company/license");
    const input = wrapper.get<HTMLInputElement>("[data-testid=license-file]");
    const file = new File([LIC], "company.lic", { type: "text/plain" });
    Object.defineProperty(input.element, "files", { value: [file], configurable: true });
    await input.trigger("change");
    await waitFor(() => !wrapper.get("[data-testid=license-upload-submit]").attributes("disabled"));
    await wrapper.get("[data-testid=license-upload-submit]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/license/upload");
    expect(bodyOf(call)).toEqual({ text: LIC });
    expect(wrapper.get("[data-testid=license-error]").text()).toBe("授權檔無法驗證（後端）");
  });

  it("diagnostics requires preview acknowledgement", async () => {
    const fetchMock = stub(license(), {
      "/api/v1/ops/diagnostics/preview": {
        explain: EXPLAIN,
        files: [
          { name: "version.json", summary: "版本 1.0.0（後端）" },
          { name: "tables.json", summary: "42 張資料表的筆數（後端）" },
        ],
      },
      "POST /api/v1/ops/diagnostics": { result: null, reveal: { token: "tok-1" }, replayed: false, version: 3, csrf: "csrf-view", receipt: { version: 3 } },
      "/api/v1/ops/diagnostics/tok-1": () => new Response(new Blob(["zip"]), { status: 200, headers: { "Content-Type": "application/zip" } }),
    });
    const { wrapper } = await mountApp("/company/license");
    const panel = wrapper.get("[data-testid=diagnostics-panel]");
    expect(panel.get("[data-testid=diagnostics-explain]").text()).toBe(EXPLAIN);
    expect(panel.get("[data-testid=diagnostics-explain]").text()).toContain("系統不會自動把診斷包傳給我們");
    const files = panel.get("[data-testid=diagnostics-files]").text();
    expect(files).toContain("version.json");
    expect(files).toContain("42 張資料表的筆數（後端）");

    // 沒勾「我已看過內容」不能產生
    const generate = panel.get("[data-testid=diagnostics-generate]");
    expect(generate.attributes("disabled")).toBeDefined();
    await generate.trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/ops/diagnostics")).toHaveLength(0);

    await panel.get("[data-testid=diagnostics-ack]").setValue(true);
    expect(panel.get("[data-testid=diagnostics-generate]").attributes("disabled")).toBeUndefined();
    await panel.get("[data-testid=diagnostics-generate]").trigger("click");
    await waitFor(() => callsTo(fetchMock, "/api/v1/ops/diagnostics/tok-1", "GET").length === 1);
    expect(bodyOf(callsTo(fetchMock, "/api/v1/ops/diagnostics")[0])).toEqual({});
    const [dl] = callsTo(fetchMock, "/api/v1/ops/diagnostics/tok-1", "GET");
    expect(header(dl, "X-Company-Id")).toBeTruthy();
    expect(wrapper.find("[data-testid=diagnostics-done]").exists()).toBe(true);
    // 下載代碼不留在瀏覽器儲存
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain("tok-1");
    expect(JSON.stringify({ ...window.localStorage })).not.toContain("tok-1");
  });
});
