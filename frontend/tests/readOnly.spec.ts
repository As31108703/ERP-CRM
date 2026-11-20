import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { callsTo, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { roleView } from "./prodHarness";
import FormDialog from "../src/ui/FormDialog.vue";
import { useWriteGuard } from "../src/lib/writeGuard";
import { createMemoryHistory } from "vue-router";
import { createAppRouter } from "../src/router";
import { setMode } from "../src/api/client";
import { useLimitsStore } from "../src/stores/limits";
import { useWorkspaceStore } from "../src/stores/workspace";
import CommandBar from "../src/ui/CommandBar.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const TRIAL_ENDED = "試用已結束，目前只能查詢與匯出。請老闆到『方案與帳單』選擇方案";

function limits(over: Record<string, unknown> = {}) {
  return {
    write_allowed: true,
    read_only_reason: null,
    message: null,
    days_left: null,
    plan_name: "標準方案",
    warnings: [],
    seats: { used: 2, limit: 5 },
    ...over,
  };
}

function ownerView(extra: string[] = []) {
  const v = roleView("owner");
  return { ...v, permissions: [...v.permissions, ...extra], nav_features: ["billing"] };
}

function stub(limitsBody: unknown, extra: Record<string, unknown> = {}) {
  return stubApi({
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": ownerView(["billing:manage", "company:export", "support:grant"]),
    "/api/v1/limits": limitsBody,
    ...extra,
  });
}

describe("read-only band and limits", () => {
  it("band shows backend message and disables save", async () => {
    const fetchMock = stub(limits({ write_allowed: false, read_only_reason: "trial_expired", message: TRIAL_ENDED, days_left: 0 }));
    const { wrapper } = await mountApp("/overview");
    expect(callsTo(fetchMock, "/api/v1/limits", "GET")).toHaveLength(1);
    const band = wrapper.get("[data-testid=read-only-band]");
    expect(band.get("[data-testid=read-only-message]").text()).toBe(TRIAL_ENDED);
    // 不是停止訂閱：不顯示可以下載的天數
    expect(band.find("[data-testid=read-only-days]").exists()).toBe(false);
    // 老闆看得到「方案與帳單」的捷徑
    expect(band.get("[data-testid=read-only-billing]").attributes("href")).toBe("/company/billing");

    // src/ui 的表單送出按鈕自動停用，title 是同一句後端訊息
    const dialog = mount(FormDialog, { props: { open: true, title: "新增客戶", fields: [{ name: "name", label: "名稱" }] }, attachTo: document.body });
    await settle();
    const submit = document.body.querySelector<HTMLButtonElement>(".dlg button[type=submit]")!;
    expect(submit.disabled).toBe(true);
    expect(submit.getAttribute("title")).toBe(TRIAL_ENDED);
    expect(document.body.querySelector("[data-testid=form-blocked]")?.textContent).toBe(TRIAL_ENDED);
    dialog.unmount();

    // 唯讀期間允許的表單（方案、匯出、支援授權）不停用
    const allowed = mount(FormDialog, {
      props: { open: true, title: "選擇方案", fields: [{ name: "x", label: "X" }], allowedWhenReadOnly: true },
      attachTo: document.body,
    });
    await settle();
    const ok = document.body.querySelector<HTMLButtonElement>(".dlg button[type=submit]")!;
    expect(ok.disabled).toBe(false);
    expect(ok.getAttribute("title")).toBeNull();
    allowed.unmount();
  });

  it("cancelled shows days left", async () => {
    const message = "已停止訂閱，目前只能查詢與匯出。要恢復使用，請老闆到『方案與帳單』重新訂閱";
    stub(limits({ write_allowed: false, read_only_reason: "cancelled", message, days_left: 83 }));
    const { wrapper } = await mountApp("/overview");
    const band = wrapper.get("[data-testid=read-only-band]");
    expect(band.get("[data-testid=read-only-message]").text()).toBe(message);
    expect(band.get("[data-testid=read-only-days]").text()).toBe("還有 83 天可以下載完整資料");
  });

  it("usage warning at 80 percent", async () => {
    stub(limits({ warnings: [{ collection: "inv_item", label: "商品", count: 8, limit: 10 }] }));
    const { wrapper } = await mountApp("/overview");
    const band = wrapper.get("[data-testid=read-only-band]");
    // 可以寫入：不是唯讀色帶、沒有唯讀訊息
    expect(band.classes()).toContain("rob--notice");
    expect(band.find("[data-testid=read-only-message]").exists()).toBe(false);
    expect(band.get("[data-testid=usage-warning]").text()).toBe("商品已用 8／10 筆（80%）");
    // 可以寫入時，表單照常可以送出
    const guard = useWriteGuard();
    expect(guard.disabled.value).toBe(false);
    expect(guard.reason.value).toBeNull();
  });

  it("self-hosted band shows the license message without a billing link", async () => {
    const message = "授權已過期，目前只能查詢與匯出。請老闆到『系統授權』上傳新的授權檔";
    stubApi({
      "/api/health": { ...PROD_HEALTH, deployment: "self_hosted" },
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": ownerView(["billing:manage", "company:export"]),
      "/api/v1/limits": limits({ write_allowed: false, read_only_reason: "license_expired", message }),
    });
    const { wrapper } = await mountApp("/overview");
    const band = wrapper.get("[data-testid=read-only-band]");
    expect(band.get("[data-testid=read-only-message]").text()).toBe(message);
    expect(band.find("[data-testid=read-only-days]").exists()).toBe(false);
    // 自架版沒有方案與帳單
    expect(band.find("[data-testid=read-only-billing]").exists()).toBe(false);
  });

  it("quick create is disabled while read-only", async () => {
    setMode("production");
    const auth = (await import("../src/stores/auth")).useAuthStore();
    auth.mode = "production";
    useWorkspaceStore().view = { workspace: { company_name: "好客商行" } } as never;
    useLimitsStore().data = limits({ write_allowed: false, read_only_reason: "trial_expired", message: TRIAL_ENDED }) as never;
    const router = createAppRouter(createMemoryHistory());
    const bar = mount(CommandBar, { global: { plugins: [router] }, attachTo: document.body });
    await settle();
    const quick = bar.findAll("button").find((b) => b.text().includes("快速新增"))!;
    expect(quick.attributes("disabled")).toBeDefined();
    expect(quick.attributes("title")).toBe(TRIAL_ENDED);
    useLimitsStore().data = limits() as never;
    await settle();
    expect(quick.attributes("disabled")).toBeUndefined();
    bar.unmount();
  });

  it("writable company without notices shows no band; 403 read_only reloads limits", async () => {
    let current = limits();
    const fetchMock = stub(() => json(200, current), {
      "POST /api/v1/crm/records": () => json(403, { error: { code: "read_only", message: TRIAL_ENDED } }),
    });
    const { wrapper } = await mountApp("/overview");
    expect(wrapper.find("[data-testid=read-only-band]").exists()).toBe(false);
    const before = callsTo(fetchMock, "/api/v1/limits", "GET").length;
    current = limits({ write_allowed: false, read_only_reason: "trial_expired", message: TRIAL_ENDED });
    const { mutate } = await import("../src/api/client");
    await mutate("POST", "/api/v1/crm/records", {}).catch(() => undefined);
    await settle();
    expect(callsTo(fetchMock, "/api/v1/limits", "GET").length).toBeGreaterThan(before);
    expect(wrapper.get("[data-testid=read-only-message]").text()).toBe(TRIAL_ENDED);
  });
});
