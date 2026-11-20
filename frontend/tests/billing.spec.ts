import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi, waitFor } from "./authHarness";
import { json } from "./overviewHarness";
import { roleView } from "./prodHarness";
import "../src/modules/billing/production/BillingPage.vue";

beforeEach(() => {
  resetClient();
  // 下載用的物件網址（jsdom 沒有實作）
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() }));
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const PAGE = "/company/billing";

function plan(code: string, name: string, over: Record<string, unknown> = {}) {
  return {
    code,
    name,
    monthly_price: 1000,
    yearly_price: 10000,
    extra_seat_monthly_price: 200,
    extra_seat_yearly_price: 2000,
    seats: 5,
    record_limit: 1000,
    rate_limit_per_minute: 600,
    modules: ["inventory", "sales"],
    module_labels: ["庫存（後端）", "銷售（後端）"],
    api_keys: 2,
    ...over,
  };
}

function billing(over: Record<string, unknown> = {}) {
  return {
    subscription: {
      plan_code: "trial",
      cycle: "monthly",
      cycle_label: "月繳（後端）",
      extra_seats: 0,
      status: "trialing",
      status_label: "試用中（後端）",
      read_only_reason: null,
      trial_ends_at: "2026-12-19T16:00:00Z",
      current_period_start: null,
      current_period_end: null,
      grace_ends_at: null,
      cancel_requested_at: null,
      read_only_until: null,
      purge_after: null,
      pending_plan_code: null,
      pending_cycle: null,
      pending_extra_seats: null,
      row_version: 1,
      // 可以做的操作與到期日由後端給（final wave B5）
      can_cancel: true,
      can_resume: false,
      until: { label: "試用到", value: "2026-12-19T16:00:00Z" },
    },
    plan: plan("trial", "試用"),
    plans: [plan("standard", "標準方案"), plan("advanced", "進階方案", { modules: ["manufacturing"], module_labels: ["製造（後端）"] })],
    usage: [{ collection: "inv_item", label: "商品", count: 8, limit: 10 }],
    seats: { used: 2, limit: 5 },
    cycles: [
      { value: "monthly", label: "月繳（後端）" },
      { value: "yearly", label: "年繳（後端）" },
    ],
    cancel_explain: "停止訂閱後唯讀 90 天（後端說明）",
    ...over,
  };
}

const BILL = {
  id: "b1",
  period_start: "2026-11-20",
  period_end: "2027-11-19",
  plan_name: "標準方案",
  total: 12600,
  status: "open",
  status_label: "待付款（後端）",
  due_date: "2026-11-20",
  einvoice_no: "AB12345678",
  paid_at: null,
};

function ownerView(features: string[] = ["billing"]) {
  const v = roleView("owner");
  return { ...v, permissions: [...v.permissions, "billing:manage", "company:export", "support:grant"], nav_features: features };
}

function stub(extra: Record<string, unknown> = {}) {
  return stubApi({
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": ownerView(),
    "/api/v1/limits": { write_allowed: true, read_only_reason: null, message: null, days_left: null, plan_name: null, warnings: [], seats: { used: 2, limit: 5 } },
    "/api/v1/billing": billing(),
    "/api/v1/billing/bills": [BILL],
    "/api/v1/company/exports": exportsOf([]),
    ...extra,
  });
}

const EXPORT_EXPLAIN = "匯出包包含公司所有資料（後端說明）。產生後 72 小時內可以下載。";
const exportsOf = (items: unknown[]) => ({ explain: EXPORT_EXPLAIN, items });

const ok = (result: unknown = "x") => () => json(200, { result, replayed: false });

describe("billing page", () => {
  it("shows plan, usage and labels from the backend", async () => {
    stub();
    const { wrapper } = await mountApp(PAGE);
    expect(wrapper.find("[data-testid=page-billing]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=billing-status]").text()).toBe("試用中（後端）");
    expect(wrapper.get("[data-testid=billing-plan]").text()).toBe("試用（月繳（後端））");
    expect(wrapper.get("[data-testid=billing-until]").text()).toBe("2026/12/20");
    expect(wrapper.get("[data-testid=usage-inv_item]").text()).toContain("商品 8／10 筆");
    expect(wrapper.get("[data-testid=plan-advanced]").text()).toContain("製造（後端）");
    expect(wrapper.get("[data-testid=choose-cycle]").text()).toContain("年繳（後端）");
    // 導覽列有「方案與帳單」與「支援授權」（雲端版的老闆）
    expect(wrapper.find("[data-testid=billing-nav]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=support-nav]").exists()).toBe(true);
    // 匯出包在方案與帳單裡，不另列
    expect(wrapper.find("[data-testid=export-nav]").exists()).toBe(false);
  });

  it("cancel, resume and the end date follow the backend flags", async () => {
    // 前端不認得的狀態：照後端的旗標與到期日顯示，不自己依狀態碼推導
    const sub = billing().subscription;
    stub({
      "/api/v1/billing": billing({
        subscription: {
          ...sub,
          status: "suspended",
          status_label: "暫停中（後端）",
          trial_ends_at: null,
          can_cancel: false,
          can_resume: true,
          until: { label: "資料保留到（後端）", value: "2027-02-18T16:00:00Z" },
        },
      }),
    });
    let { wrapper } = await mountApp(PAGE);
    expect(wrapper.get("[data-testid=billing-status]").text()).toBe("暫停中（後端）");
    expect(wrapper.text()).toContain("資料保留到（後端）");
    expect(wrapper.get("[data-testid=billing-until]").text()).toBe("2027/02/19");
    expect(wrapper.find("[data-testid=billing-resume]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=billing-cancel]").exists()).toBe(false);
    wrapper.unmount();

    // 沒有到期日、兩個操作都不行
    resetClient();
    stub({ "/api/v1/billing": billing({ subscription: { ...sub, status: "active", can_cancel: false, can_resume: false, until: null } }) });
    ({ wrapper } = await mountApp(PAGE));
    expect(wrapper.find("[data-testid=billing-until]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=billing-resume]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=billing-cancel]").exists()).toBe(false);
  });

  it("choose plan sends cycle and seats", async () => {
    const fetchMock = stub({ "POST /api/v1/billing/choose-plan": ok("standard") });
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=plan-advanced] input").setValue(true);
    await wrapper.get("[data-testid=choose-cycle]").setValue("yearly");
    await wrapper.get("[data-testid=choose-seats]").setValue("3");
    expect(wrapper.get("[data-testid=choose-estimate]").text()).toBe("預估每期 NT$ 16,000（未稅）");
    await wrapper.get("[data-testid=choose-submit]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/billing/choose-plan");
    expect(bodyOf(call)).toEqual({ plan_code: "advanced", cycle: "yearly", extra_seats: 3 });
    expect(header(call, "X-Company-Id")).toBeTruthy();
    expect(header(call, "Idempotency-Key")).toBeTruthy();
  });

  it("choose plan shows the backend refusal as is", async () => {
    const message = "已有待付款的帳單，請先付款，或請我們作廢這張帳單後再改方案";
    stub({ "POST /api/v1/billing/choose-plan": () => json(409, { error: { code: "bill_open", message } }) });
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=choose-submit]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=choose-error]").text()).toBe(message);
  });

  it("cancel requires download checkbox", async () => {
    const fetchMock = stub({
      "POST /api/v1/billing/cancel": ok("cancelled"),
      "/api/v1/company/exports": exportsOf([
        { id: "e1", status: "ready", status_label: "可以下載（後端）", created_at: "2026-11-20T01:00:00Z", expires_at: "2026-11-23T01:00:00Z", size_bytes: 2048, error_code: null },
      ]),
      "/api/v1/company/export/e1": () => new Response(new Blob(["zip"]), { status: 200, headers: { "Content-Type": "application/zip" } }),
    });
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=billing-cancel]").trigger("click");
    await settle();
    const q = <T extends Element>(id: string) => document.body.querySelector<T>(`[data-testid=${id}]`);
    // 第 1 段：後端的說明
    expect(q("cancel-explain")?.textContent).toBe("停止訂閱後唯讀 90 天（後端說明）");
    q<HTMLButtonElement>("cancel-next")!.click();
    await settle();
    // 第 2 段：匯出包與勾選
    expect(document.body.querySelector(".dlg [data-testid=export-e1]")?.textContent).toContain("可以下載（後端）");
    // 焦點移到第 2 段的標題
    expect(document.activeElement).toBe(q("cancel-step2"));
    const submit = q<HTMLButtonElement>("cancel-submit")!;
    expect(submit.disabled).toBe(true);
    submit.click();
    await settle();
    expect(callsTo(fetchMock, "/api/v1/billing/cancel")).toHaveLength(0);
    // 還沒在這個對話框裡下載：勾選框停用並說明
    expect(q<HTMLInputElement>("cancel-confirm")!.disabled).toBe(true);
    expect(q("cancel-download-hint")).not.toBeNull();
    // 對話框裡的匯出包區塊（頁面下方也有一份）
    document.body.querySelector<HTMLButtonElement>(".dlg [data-testid=export-download-e1]")!.click();
    await waitFor(() => !q<HTMLInputElement>("cancel-confirm")!.disabled);
    expect(callsTo(fetchMock, "/api/v1/company/export/e1", "GET")).toHaveLength(1);
    expect(q("cancel-download-hint")).toBeNull();
    const box = q<HTMLInputElement>("cancel-confirm")!;
    box.checked = true;
    box.dispatchEvent(new Event("change"));
    await settle();
    expect(q<HTMLButtonElement>("cancel-submit")!.disabled).toBe(false);
    q<HTMLButtonElement>("cancel-submit")!.click();
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/billing/cancel");
    expect(bodyOf(call)).toEqual({ confirm_downloaded: true });
    expect(q("cancel-dialog")).toBeNull();
  });

  it("export request then download link", async () => {
    let exports: unknown[] = [];
    const fetchMock = stub({
      "/api/v1/company/exports": () => json(200, exportsOf(exports)),
      "POST /api/v1/company/export": () => {
        exports = [
          { id: "e1", status: "queued", status_label: "產生中（後端）", created_at: "2026-11-20T01:00:00Z", expires_at: null, size_bytes: null, error_code: null },
        ];
        return json(200, { result: "e1", replayed: false });
      },
      "/api/v1/company/export/e1": () => new Response(new Blob(["zip"]), { status: 200, headers: { "Content-Type": "application/zip" } }),
    });
    const { wrapper } = await mountApp(PAGE);
    expect(wrapper.get("[data-testid=export-explain]").text()).toBe(EXPORT_EXPLAIN);
    await wrapper.get("[data-testid=export-request]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/company/export")).toHaveLength(1);
    expect(bodyOf(callsTo(fetchMock, "/api/v1/company/export")[0])).toEqual({});
    expect(wrapper.get("[data-testid=export-e1]").text()).toContain("產生中（後端）");
    expect(wrapper.find("[data-testid=export-download-e1]").exists()).toBe(false);
    // 產生完成後重新整理：出現下載
    exports = [
      { id: "e1", status: "ready", status_label: "可以下載（後端）", created_at: "2026-11-20T01:00:00Z", expires_at: "2026-11-23T01:00:00Z", size_bytes: 3 * 1024 * 1024, error_code: null },
    ];
    await wrapper.get("[data-testid=export-refresh]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=export-e1]").text()).toContain("可以下載（後端）");
    await wrapper.get("[data-testid=export-download-e1]").trigger("click");
    await waitFor(() => callsTo(fetchMock, "/api/v1/company/export/e1", "GET").length === 1);
    const [dl] = callsTo(fetchMock, "/api/v1/company/export/e1", "GET");
    expect(header(dl, "X-Company-Id")).toBeTruthy();
  });

  it("bills list with invoice link", async () => {
    const fetchMock = stub({
      "/api/v1/billing/bills/b1/invoice.pdf": () => new Response(new Blob(["%PDF"]), { status: 200, headers: { "Content-Type": "application/pdf" } }),
    });
    const { wrapper } = await mountApp(PAGE);
    const row = wrapper.get("[data-testid=bill-b1]");
    expect(row.text()).toContain("2026/11/20–2027/11/19・標準方案");
    expect(row.text()).toContain("NT$ 12,600");
    expect(row.text()).toContain("待付款（後端）");
    expect(row.text()).toContain("AB12345678");
    await wrapper.get("[data-testid=bill-invoice-b1]").trigger("click");
    await waitFor(() => callsTo(fetchMock, "/api/v1/billing/bills/b1/invoice.pdf", "GET").length === 1);
    expect(wrapper.find("[data-testid=bills-error]").exists()).toBe(false);
  });

  it("plan seats below usage is shown verbatim", async () => {
    const message = "目前有 6 位成員（記帳士不佔名額），標準方案加上加購最多 5 人。請先移除成員，或增加加購人數";
    stub({ "POST /api/v1/billing/choose-plan": () => json(409, { error: { code: "plan_seats_below_usage", message, detail: { used: 6, seats: 5 } } }) });
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=choose-submit]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=choose-error]").text()).toBe(message);
  });

  it("expired export download shows the backend message and reloads", async () => {
    const message = "這個匯出包已經超過 72 小時，請重新申請完整資料匯出包";
    let expired = false;
    const fetchMock = stub({
      "/api/v1/company/exports": () =>
        json(
          200,
          exportsOf([
            { id: "e1", status: expired ? "expired" : "ready", status_label: expired ? "已過期（後端）" : "可以下載（後端）", created_at: "2026-11-17T01:00:00Z", expires_at: "2026-11-20T01:00:00Z", size_bytes: 10, error_code: null },
          ]),
        ),
      "/api/v1/company/export/e1": () => {
        expired = true;
        return json(410, { error: { code: "export_expired", message } });
      },
    });
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=export-download-e1]").trigger("click");
    await waitFor(() => wrapper.find("[data-testid=export-error]").exists());
    expect(wrapper.get("[data-testid=export-error]").text()).toBe(message);
    expect(callsTo(fetchMock, "/api/v1/company/exports", "GET").length).toBeGreaterThanOrEqual(2);
    expect(wrapper.get("[data-testid=export-e1]").text()).toContain("已過期（後端）");
    expect(wrapper.find("[data-testid=export-download-e1]").exists()).toBe(false);
  });

  it("billing nav is hidden while billing is not active", async () => {
    stub({ "/api/v1/workspace/view": ownerView([]), "/api/v1/billing": () => json(404, { error: { code: "not_found", message: "找不到資源" } }), "/api/v1/billing/bills": () => json(404, { error: { code: "not_found", message: "找不到資源" } }) });
    const { wrapper } = await mountApp(PAGE);
    expect(wrapper.find("[data-testid=billing-nav]").exists()).toBe(false);
    // 沒有方案與帳單的入口時，導覽列另列完整資料匯出包
    expect(wrapper.get("[data-testid=export-nav]").attributes("href")).toBe("/company/export");
    // 直接打開網址：說明尚未開放，匯出包照常可用
    expect(wrapper.get("[data-testid=billing-not-open]").text()).toBe("方案與帳單尚未開放。");
    expect(wrapper.find("[data-testid=billing-load-error]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=export-panel]").exists()).toBe(true);
  });

  it("billing page is cloud only", async () => {
    stubApi({
      "/api/health": { ...PROD_HEALTH, deployment: "self_hosted" },
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": ownerView(),
      "/api/v1/company/exports": exportsOf([]),
    });
    const { wrapper, router } = await mountApp(PAGE);
    expect(router.currentRoute.value.path).not.toBe(PAGE);
    expect(wrapper.find("[data-testid=billing-nav]").exists()).toBe(false);
    // 自架版的匯出包另有一頁
    expect(wrapper.find("[data-testid=export-nav]").exists()).toBe(true);
    await router.push("/company/export");
    await settle();
    expect(wrapper.find("[data-testid=page-export]").exists()).toBe(true);
  });
});
