import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createMemoryHistory, createRouter } from "vue-router";
import App from "../src/App.vue";
import { getSession, setMode, setSession } from "../src/api/client";
import ProductionHomePage from "../src/modules/company/ProductionHomePage.vue";
import { routes } from "../src/router";
import GuideBar from "../src/ui/GuideBar.vue";
import type { Guide, GuideStepView } from "../src/api/types";
import { useAuthStore } from "../src/stores/auth";
import { NAVIGATE_FRESH_MS, useGuideStore } from "../src/stores/guide";
import { useUiStore } from "../src/stores/ui";
import { useWorkspaceStore } from "../src/stores/workspace";
import { json } from "./overviewHarness";
import { flush, workspace } from "./pageHarness";

/** 掛載過的 App 在每個測試後卸載，避免殘留的鍵盤監聽影響下一個測試。 */
const mounted: { unmount: () => void }[] = [];

afterEach(() => {
  for (const w of mounted.splice(0)) {
    try {
      w.unmount();
    } catch {
      // 測試中已自行卸載
    }
  }
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

function step(id: string, stage: "setup" | "flow", module: string | null, kind: string | null, done: boolean): GuideStepView {
  return { id, stage, title: `步驟標題-${id}`, body: `步驟說明-${id}`, module, kind, done };
}

/** 第一段五步：工作區（已完成）、客戶（已完成）、充值（current）、進貨、買家錢包。 */
function setupGuide(over: Partial<Guide> = {}): Guide {
  const steps = [
    step("workspace", "setup", null, null, true),
    step("customer", "setup", "crm", "customer", true),
    step("fund-business", "setup", "wallets", "wallet", false),
    step("receive", "setup", "inventory", "product", false),
    step("buyer", "setup", "wallets", "wallet", false),
  ];
  return {
    mode: "guided",
    stage: "setup",
    flow: null,
    available_flows: [{ id: "sales", title: "完成一筆銷售", modules: ["inventory", "wallets", "sales"] }],
    steps,
    current: "fund-business",
    setup_total: 5,
    setup_done: 2,
    flow_total: 0,
    flow_done: 0,
    ...over,
  };
}

/** 把 setupGuide 往前推一步：充值完成，current 變成進貨。 */
function advanced(): Guide {
  const g = setupGuide();
  return {
    ...g,
    steps: g.steps.map((s) => (s.id === "fund-business" ? { ...s, done: true } : s)),
    current: "receive",
    setup_done: 3,
  };
}

const FULL_GUIDE: Guide = {
  mode: "full",
  stage: "done",
  flow: null,
  available_flows: [],
  steps: [],
  current: null,
  setup_total: 0,
  setup_done: 0,
  flow_total: 0,
  flow_done: 0,
};

async function mountApp(path: string, guide: Guide | null) {
  vi.stubGlobal("fetch", vi.fn(async () => json(404, { error: { code: "not_found", message: "找不到資源" } })));
  setActivePinia(createPinia());
  const store = useWorkspaceStore();
  store.view = {
    workspace: workspace({ modules: ["inventory", "sales", "wallets", "services", "crm", "administration"] }),
    csrf: "c",
    version: 7,
  };
  store.loaded = true;
  const g = useGuideStore();
  g.guide = guide;
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/m/:module", name: "module", component: { render: () => null } },
      { path: "/:rest(.*)*", component: { render: () => null } },
    ],
  });
  await router.push(path);
  await router.isReady();
  const wrapper = mount(App, { global: { plugins: [router] }, attachTo: document.body });
  mounted.push(wrapper);
  await flush();
  return { wrapper, router, store, g };
}

function railLinks(wrapper: ReturnType<typeof mount>) {
  return wrapper.findAll("nav.rail a").map((a) => `${a.text()}→${a.attributes("href")}`);
}

describe("guide", () => {
  it("nav rail shows ordered steps and dims other modules in guided mode", async () => {
    const { wrapper } = await mountApp("/overview", setupGuide());
    const items = wrapper.findAll("[data-testid=guide-steps] li");
    expect(items.map((li) => li.find("[data-testid=guide-step-title]").text())).toEqual([
      "步驟標題-workspace",
      "步驟標題-customer",
      "步驟標題-fund-business",
      "步驟標題-receive",
      "步驟標題-buyer",
    ]);
    expect(items.map((li) => li.find("[data-testid=guide-step-done]").exists())).toEqual([true, true, false, false, false]);
    const current = items[2].get("a");
    expect(current.attributes("aria-current")).toBe("step");
    expect(current.attributes("href")).toBe("/m/wallets");
    expect(items.filter((li) => li.find("[aria-current=step]").exists())).toHaveLength(1);
    // 沒有自己頁面的「建立工作區」回到首頁；其他步驟走模組頁。
    expect(items[0].get("a").attributes("href")).toBe("/overview");
    expect(items[3].get("a").attributes("href")).toBe("/m/inventory");

    const others = wrapper.get("[data-testid=guide-others]");
    expect(others.text()).toContain("其他功能");
    expect(others.classes()).toContain("rail__group--dim");
    const hrefs = others.findAll("a").map((a) => a.attributes("href"));
    expect(hrefs).toEqual(expect.arrayContaining(["/m/sales", "/m/services", "/administration", "/settings"]));
    // 引導期間不顯示流程教學入口（§5.2）。
    expect(hrefs).not.toContain("/learning");
    // 其他功能仍是可點擊的連結（使用者不會被鎖住）。
    for (const a of others.findAll("a")) {
      expect(a.attributes("aria-disabled")).toBeUndefined();
      expect(a.attributes("tabindex")).not.toBe("-1");
    }
    expect(wrapper.find("[data-testid=guide-bar]").exists()).toBe(false); // 首頁不重複顯示提示列
  });

  it("full mode shows normal nav", async () => {
    const plain = await mountApp("/m/sales", null);
    const expected = railLinks(plain.wrapper);
    expect(expected).toContain("沉浸教學→/learning");
    plain.wrapper.unmount();
    document.body.innerHTML = "";

    const { wrapper } = await mountApp("/m/sales", FULL_GUIDE);
    expect(railLinks(wrapper)).toEqual(expected);
    expect(wrapper.find("[data-testid=guide-steps]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=guide-others]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=guide-bar]").exists()).toBe(false);
  });

  it("guide bar shows step n of m and title", async () => {
    const { wrapper, g } = await mountApp("/m/wallets", setupGuide());
    const bar = wrapper.get("[data-testid=guide-bar]");
    expect(bar.text()).toContain("第 3 步／共 5 步：步驟標題-fund-business");
    expect(bar.text()).toContain("步驟說明-fund-business");
    expect(wrapper.find("[data-testid=guide-next]").exists()).toBe(false);

    // current 完成後（後端重新判定），停在剛完成步驟的頁面上出現「前往下一步」。
    g.guide = advanced();
    await flush();
    const next = wrapper.get("[data-testid=guide-next]");
    expect(next.text()).toContain("前往下一步");
    expect(next.attributes("href")).toBe("/m/inventory");
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("步驟標題-fund-business");

    // N 與 M 依當前段落計算：第二段的步驟從 1 起算。
    const setupDone = setupGuide().steps.map((s) => ({ ...s, done: true }));
    g.guide = setupGuide({
      stage: "flow",
      flow: "sales",
      steps: [...setupDone, step("order", "flow", "sales", "order", true), step("pay", "flow", "sales", "order", false), step("ship", "flow", "sales", "order", false)],
      current: "pay",
    });
    await flush();
    await wrapper.vm.$router.push("/m/sales");
    await flush();
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("第 2 步／共 3 步：步驟標題-pay");
  });

  it("guide bar offers return when off path", async () => {
    const { wrapper } = await mountApp("/m/crm", setupGuide());
    const back = wrapper.get("[data-testid=guide-return]");
    expect(back.text()).toContain("回到第 3 步");
    expect(back.attributes("href")).toBe("/m/wallets");
    expect(wrapper.find("[data-testid=guide-next]").exists()).toBe(false);
  });

  it("guide bar fits mobile layout", async () => {
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query: string) => ({
        matches: query.includes("max-width"),
        media: query,
        addEventListener: () => {},
        removeEventListener: () => {},
      })),
    );
    const { wrapper } = await mountApp("/m/wallets", setupGuide());
    const bar = wrapper.get("[data-testid=guide-bar]");
    // 一行標題加一個按鈕：預設收合，說明不顯示。
    const toggle = bar.get("[data-testid=guide-toggle]");
    expect(toggle.attributes("aria-expanded")).toBe("false");
    expect(toggle.text()).toContain("第 3 步／共 5 步：步驟標題-fund-business");
    // aria-controls 指向的元素一直存在，收合時以 hidden 隱藏。
    const controls = toggle.attributes("aria-controls")!;
    const body = bar.get(`#${controls}`);
    expect(body.attributes("data-testid")).toBe("guide-body");
    expect(body.attributes("hidden")).toBeDefined();
    expect(bar.findAll("a")).toHaveLength(1);
    await toggle.trigger("click");
    expect(toggle.attributes("aria-expanded")).toBe("true");
    expect(bar.get(`#${controls}`).attributes("hidden")).toBeUndefined();
    expect(bar.get("[data-testid=guide-body]").text()).toContain("步驟說明-fund-business");
    await toggle.trigger("click");
    expect(bar.get(`#${controls}`).attributes("hidden")).toBeDefined();
  });

  it("no-flow workspace finishing setup does not claim a transaction", async () => {
    const setupDone = setupGuide().steps.map((s) => ({ ...s, done: true }));
    const noFlow = setupGuide({ available_flows: [], stage: "done", flow: null, current: null, steps: setupDone, setup_done: 5 });
    const { wrapper, g } = await mountApp("/m/sales", noFlow);
    let bar = wrapper.get("[data-testid=guide-bar]");
    expect(bar.text()).toContain("開店設定完成");
    expect(bar.text()).not.toContain("完整交易");

    // 選流程階段同樣是開店設定完成。
    g.guide = setupGuide({ stage: "choose", current: null, steps: setupDone });
    await flush();
    bar = wrapper.get("[data-testid=guide-bar]");
    expect(bar.text()).toContain("開店設定完成");
    expect(bar.text()).toContain("選擇");

    // 真的跑完一條流程才是完整交易。
    g.guide = setupGuide({
      stage: "done",
      flow: "sales",
      current: null,
      steps: [...setupDone, step("order", "flow", "sales", "order", true)],
      flow_total: 1,
      flow_done: 1,
    });
    await flush();
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("你完成了一筆完整交易");
  });

  it("reaching done on a module page unlocks once and the bar points to the overview", async () => {
    const setupDone = setupGuide().steps.map((s) => ({ ...s, done: true }));
    const flowSteps = (shipped: boolean) => [
      ...setupDone,
      step("order", "flow", "sales", "order", true),
      step("pay", "flow", "sales", "order", true),
      step("ship", "flow", "sales", "order", shipped),
    ];
    const shipping = setupGuide({ stage: "flow", flow: "sales", steps: flowSteps(false), current: "ship", flow_total: 3, flow_done: 2 });
    const { wrapper, g } = await mountApp("/m/sales", shipping);
    const posts: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (init?.method === "POST") {
          posts.push(url);
          return json(200, FULL_GUIDE);
        }
        return json(404, { error: { code: "not_found", message: "找不到資源" } });
      }),
    );
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("第 3 步／共 3 步：步驟標題-ship");

    // 出貨後重新判定為 done：不必按按鈕，自動解鎖一次。
    g.guide = setupGuide({ stage: "done", flow: "sales", steps: flowSteps(true), current: null, flow_total: 3, flow_done: 3 });
    await flush();
    await flush();
    expect(posts).toEqual(["/api/v1/guide/finish"]);
    expect(g.active).toBe(false);
    expect(wrapper.find("[data-testid=guide-steps]").exists()).toBe(false);

    // 留在銷售頁：提示列改為完成訊息，連到工作總覽的完成卡片。
    const bar = wrapper.get("[data-testid=guide-bar]");
    expect(bar.text()).toContain("你完成了一筆完整交易");
    const home = bar.get("[data-testid=guide-bar-home]");
    expect(home.attributes("href")).toBe("/overview");
    expect(wrapper.find("[data-testid=guide-home]").exists()).toBe(false);

    // 關閉完成卡片後提示列也消失；同一個狀態不會再送 finish。
    g.dismissCompletion();
    await flush();
    expect(wrapper.find("[data-testid=guide-bar]").exists()).toBe(false);
    expect(posts).toHaveLength(1);
  });

  it("guide write 403 refreshes the workspace like a stale tab", async () => {
    const seen: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        seen.push(`${init?.method ?? "GET"} ${url}`);
        if (init?.method === "POST") return json(403, { error: { code: "csrf_invalid", message: "CSRF 驗證失敗" } });
        if (url === "/api/v1/workspace/view") return json(200, { workspace: null, csrf: "fresh", version: 0 });
        return json(404, { error: { code: "not_found", message: "找不到資源" } });
      }),
    );
    setActivePinia(createPinia());
    setSession({ csrf: "stale", version: 4 });
    const store = useWorkspaceStore();
    store.view = { workspace: workspace(), csrf: "stale", version: 4 };
    const g = useGuideStore();
    g.guide = setupGuide();
    expect(await g.skip()).toBeNull();
    // 另一個分頁已清除工作區：重新讀取後取得新的 CSRF，引導回到沒有工作區的狀態。
    expect(seen).toContain("GET /api/v1/workspace/view");
    expect(getSession().csrf).toBe("fresh");
    expect(store.hasWorkspace).toBe(false);
    expect(g.guide).toBeNull();
    expect(g.error).toBe("CSRF 驗證失敗");
    expect(g.busy).toBe(false);
  });

  it("step without a module goes to the guide home", () => {
    setActivePinia(createPinia());
    useWorkspaceStore().view = { workspace: workspace(), csrf: "c", version: 1 };
    const g = useGuideStore();
    expect(g.stepPath(step("workspace", "setup", null, null, true))).toBe("/overview");
    expect(g.stepPath(step("customer", "setup", "crm", "customer", true))).toBe("/m/crm");
  });

  it("step page follows the record kind", () => {
    setActivePinia(createPinia());
    const store = useWorkspaceStore();
    store.view = { workspace: workspace({ modules: ["crm", "services", "sales"] }), csrf: "c", version: 1 };
    const g = useGuideStore();
    // 報價在啟用服務模組時歸到服務頁（moduleOfKind），不是步驟上的 crm。
    expect(g.stepPath(step("quote", "flow", "crm", "quote", false))).toBe("/m/services");
    store.view = { workspace: workspace({ modules: ["crm", "sales"] }), csrf: "c", version: 1 };
    expect(g.stepPath(step("quote", "flow", "crm", "quote", false))).toBe("/m/crm");
    // 種類對應的模組未啟用：回到引導首頁。
    expect(g.stepPath(step("order", "flow", "sales", "order", false))).toBe("/m/sales");
    expect(g.stepPath(step("bom", "flow", "manufacturing", "bom", false))).toBe("/overview");
    // 沒有種類時沿用 module。
    expect(g.stepPath(step("misc", "flow", "sales", null, false))).toBe("/m/sales");
    expect(g.stepPath(step("misc", "flow", "inventory", null, false))).toBe("/overview");
  });

  it("guide bar treats the kind page as the current step page", async () => {
    const quoteGuide = setupGuide({
      stage: "flow",
      flow: "service",
      steps: [...setupGuide().steps.map((s) => ({ ...s, done: true })), step("quote", "flow", "crm", "quote", false)],
      current: "quote",
      setup_done: 5,
      flow_total: 1,
    });
    const { wrapper, router } = await mountApp("/m/services", quoteGuide);
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("第 1 步／共 1 步");
    expect(wrapper.find("[data-testid=guide-return]").exists()).toBe(false);
    await router.push("/m/crm");
    await flush();
    expect(wrapper.get("[data-testid=guide-return]").attributes("href")).toBe("/m/services");
  });

  it("guided mode hides global search and its shortcut", async () => {
    const { wrapper } = await mountApp("/overview", setupGuide());
    const ui = useUiStore();
    expect(wrapper.findAll("button").some((b) => b.text().includes("搜尋工作區"))).toBe(false);
    expect(wrapper.findAll("button").some((b) => b.text().includes("快速新增"))).toBe(true);
    const event = new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true, cancelable: true });
    document.body.dispatchEvent(event);
    await flush();
    expect(ui.searchOpen).toBe(false);
    expect(event.defaultPrevented).toBe(false);
    expect(ui.openSearch()).toBe(false);
  });

  it("full mode keeps global search and its shortcut", async () => {
    const { wrapper } = await mountApp("/overview", FULL_GUIDE);
    const ui = useUiStore();
    expect(wrapper.findAll("button").some((b) => b.text().includes("搜尋工作區"))).toBe(true);
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true, cancelable: true }));
    await flush();
    expect(ui.searchOpen).toBe(true);
  });

  it("guide error clears on navigation", async () => {
    const { g, router } = await mountApp("/settings", FULL_GUIDE);
    g.error = "舊的錯誤";
    await router.push("/m/sales");
    await flush();
    expect(g.error).toBe("");
  });

  it("desktop guide bar starts expanded", async () => {
    vi.stubGlobal("matchMedia", vi.fn((query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} })));
    const { wrapper } = await mountApp("/m/wallets", setupGuide());
    expect(wrapper.get("[data-testid=guide-toggle]").attributes("aria-expanded")).toBe("true");
    expect(wrapper.get("[data-testid=guide-body]").text()).toContain("步驟說明-fund-business");
  });

  it("preference calls send csrf only", async () => {
    const calls: [string, RequestInit][] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        calls.push([url, init]);
        return json(200, setupGuide({ stage: "choose", current: null }));
      }),
    );
    setActivePinia(createPinia());
    setSession({ csrf: "csrf-1", version: 9 });
    const g = useGuideStore();
    await g.skip();
    await g.chooseFlow("sales");
    await g.restart();
    await g.finish();
    expect(calls.map(([u, i]) => `${i.method} ${u}`)).toEqual([
      "POST /api/v1/guide/skip",
      "POST /api/v1/guide/flow",
      "POST /api/v1/guide/restart",
      "POST /api/v1/guide/finish",
    ]);
    for (const [, init] of calls) {
      const headers = init.headers as Record<string, string>;
      expect(headers["x-csrf-token"]).toBe("csrf-1");
      expect(headers).not.toHaveProperty("Idempotency-Key");
      expect(headers).not.toHaveProperty("If-Match-Version");
    }
    expect(JSON.parse(String(calls[1][1].body))).toEqual({ flow: "sales" });
    expect(JSON.parse(String(calls[0][1].body))).toEqual({});
    expect(g.guide?.stage).toBe("choose");
  });

  it("preference failure keeps the guide and reports the error", async () => {
    const seen: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        seen.push(`${init?.method ?? "GET"} ${url}`);
        if (init?.method === "POST") return json(409, { error: { code: "guide_incomplete", message: "引導尚未完成" } });
        return json(200, advanced());
      }),
    );
    setActivePinia(createPinia());
    useWorkspaceStore().view = { workspace: workspace(), csrf: "c", version: 1 };
    const g = useGuideStore();
    g.guide = setupGuide();
    expect(await g.finish()).toBeNull();
    // 409 代表畫面狀態已過期：重新讀取，並保留錯誤訊息給畫面顯示。
    expect(seen).toEqual(["POST /api/v1/guide/finish", "GET /api/v1/guide"]);
    expect(g.error).toBe("引導尚未完成");
    expect(g.guide?.current).toBe("receive");
    expect(g.busy).toBe(false);
  });

  it("load follows every workspace refresh and never blocks", async () => {
    const VIEW = { workspace: workspace(), csrf: "c1", version: 3, report: null };
    let guideStatus = 200;
    const seen: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        seen.push(url);
        if (url === "/api/v1/workspace/view") return json(200, VIEW);
        if (url === "/api/v1/guide") return guideStatus === 200 ? json(200, setupGuide()) : json(500, { error: { code: "internal_error", message: "x" } });
        return json(404, { error: { code: "not_found", message: "找不到資源" } });
      }),
    );
    setActivePinia(createPinia());
    const store = useWorkspaceStore();
    const g = useGuideStore();
    await store.refresh();
    expect(seen).toContain("/api/v1/guide");
    expect(g.active).toBe(true);
    expect(g.currentStep?.id).toBe("fund-business");
    expect(g.stepPath(g.currentStep!)).toBe("/m/wallets");

    // GET 失敗：guide 為 null，顯示完整選單。
    guideStatus = 500;
    await store.refresh();
    expect(g.guide).toBeNull();
    expect(g.active).toBe(false);
    expect(store.error).toBe("");

    // 沒有工作區：不呼叫 API。
    seen.length = 0;
    guideStatus = 200;
    store.view = { workspace: null, csrf: "c1", version: 0 };
    await g.load();
    expect(g.guide).toBeNull();
    expect(seen).not.toContain("/api/v1/guide");
  });

  it("load ignores malformed responses", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json(200, { total: 0, items: [] })));
    setActivePinia(createPinia());
    const store = useWorkspaceStore();
    store.view = { workspace: workspace(), csrf: "c", version: 1 };
    const g = useGuideStore();
    await g.load();
    expect(g.guide).toBeNull();
  });
});

describe("production guide", () => {
  /** 零售範本走「完成一次進貨與門市銷售」：採購單已確認，目前在匯入門市銷售。 */
  function retailGuide(): Guide {
    const setup = [
      step("workspace", "setup", null, null, true),
      step("company-profile", "setup", "company", "company-profile", true),
      step("customer", "setup", "crm", "customer", true),
      step("item", "setup", "inventory", "erp-items", true),
    ];
    return {
      mode: "guided",
      stage: "flow",
      flow: "retail-store",
      available_flows: [
        { id: "retail-store", title: "完成一次進貨與門市銷售", modules: ["inventory", "purchasing", "retail"] },
        { id: "customer-order", title: "完成一張公司客戶訂單", modules: ["inventory", "sales"] },
      ],
      steps: [
        ...setup,
        step("po", "flow", "purchasing", "erp-pur-orders", true),
        { ...step("store-sale", "flow", "retail", "erp-rtl-store-sale-import", false), sample: "/api/v1/retail/store-sales/sample.csv" },
      ],
      current: "store-sale",
      setup_total: 4,
      setup_done: 4,
      flow_total: 2,
      flow_done: 1,
      cost_close_hint: true,
    };
  }

  async function mountProduction(component: object, path: string) {
    const fetchMock = vi.fn(async () => new Response("日期,條碼\n", { status: 200, headers: { "Content-Type": "text/csv" } }));
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() }));
    setActivePinia(createPinia());
    // auth store 建立時把 api client 的模式設回預設值，之後再切到正式模式
    useAuthStore();
    setMode("production");
    const store = useWorkspaceStore();
    store.companyView = {
      mode: "production",
      company: { id: "c1", name: "好客商行", tax_id: "04595257", industry: "retail" },
      roles: ["owner"],
      permissions: ["company:read", "crm:read", "cost:read", "guide:write"],
      modules: ["inventory", "purchasing", "sales", "retail", "crm"],
      guide: null,
      csrf: "c",
    };
    store.loaded = true;
    useGuideStore().guide = retailGuide();
    const router = createRouter({ history: createMemoryHistory(), routes });
    await router.push(path);
    await router.isReady();
    const wrapper = mount(component, { global: { plugins: [router] }, attachTo: document.body });
    mounted.push(wrapper);
    await flush();
    return { wrapper, fetchMock, router };
  }

  afterEach(() => setMode("simulation"));

  it("production flow step links to erp page and sample download", async () => {
    const { wrapper, fetchMock } = await mountProduction(ProductionHomePage, "/overview");
    const link = (id: string) => wrapper.get(`[data-testid=guide-step-${id}] [data-testid=guide-step-link]`).attributes("href");
    expect(link("po")).toBe("/erp/purchasing/orders");
    expect(link("store-sale")).toBe("/erp/retail/store-sales/import");
    expect(link("item")).toBe("/erp/items");
    expect(link("company-profile")).toBe("/company");
    // 不是路由名稱的種類（客戶）依紀錄種類找模組頁
    expect(link("customer")).toBe("/m/crm");
    expect(wrapper.get("[data-testid=guide-step-store-sale]").attributes("aria-current")).toBe("step");
    expect(wrapper.find("[data-testid=guide-step-po] [data-testid=guide-step-sample]").exists()).toBe(false);

    await wrapper.get("[data-testid=guide-step-store-sale] [data-testid=guide-step-sample]").trigger("click");
    await flush();
    expect(fetchMock.mock.calls.map((c) => String((c as unknown[])[0]))).toContain("/api/v1/retail/store-sales/sample.csv");

    // 月底成本結算提示：只是提示卡片，連到成本結算精靈
    const hint = wrapper.get("[data-testid=cost-close-hint]");
    expect(hint.text()).toContain("月底到了，跟著步驟完成第一次成本結算");
    expect(hint.get("[data-testid=cost-close-link]").attributes("href")).toBe("/erp/costing/close");
  });

  it("production migration step links to the migration wizard", async () => {
    // SP6：引導的「從舊系統搬資料」步驟（後端 kind `erp-migration`）連到 /erp/migration
    const { wrapper } = await mountProduction(ProductionHomePage, "/overview");
    const g = retailGuide();
    useGuideStore().guide = { ...g, steps: [g.steps[0], step("migration", "setup", "migration", "erp-migration", false), ...g.steps.slice(1)] };
    await flush();
    expect(wrapper.get("[data-testid=guide-step-migration] [data-testid=guide-step-link]").attributes("href")).toBe("/erp/migration");
  });

  it("production guide bar on the step page offers the sample file", async () => {
    const { wrapper, fetchMock } = await mountProduction(GuideBar, "/erp/retail/store-sales/import");
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("第 2 步／共 2 步：步驟標題-store-sale");
    await wrapper.get("[data-testid=guide-sample]").trigger("click");
    await flush();
    expect(fetchMock.mock.calls.map((c) => String((c as unknown[])[0]))).toContain("/api/v1/retail/store-sales/sample.csv");
  });

  it("production guide bar treats a document page as the step page", async () => {
    const g = retailGuide();
    const { wrapper } = await mountProduction(GuideBar, "/erp/purchasing/orders/abc");
    useGuideStore().guide = { ...g, steps: g.steps.map((s) => (s.id === "po" ? { ...s, done: false } : s)), current: "po" };
    await flush();
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("第 1 步／共 2 步：步驟標題-po");
    expect(wrapper.find("[data-testid=guide-return]").exists()).toBe(false);
  });

  it("production route change reloads the guide so background-job steps show up", async () => {
    const { fetchMock, router } = await mountProduction(GuideBar, "/erp/purchasing/orders");
    const guideCalls = () => fetchMock.mock.calls.filter((c) => String((c as unknown[])[0]) === "/api/v1/guide").length;
    expect(guideCalls()).toBe(0);
    await router.push("/erp/retail/store-sales/import");
    await flush();
    expect(guideCalls()).toBe(1);
  });

  it("a route change right after a write's guide load does not load it again", async () => {
    const { fetchMock, router } = await mountProduction(GuideBar, "/erp/purchasing/orders");
    const guideCalls = () => fetchMock.mock.calls.filter((c) => String((c as unknown[])[0]) === "/api/v1/guide").length;
    const now = vi.spyOn(Date, "now").mockReturnValue(1_000_000);
    try {
      // 寫入成功後 workspace store 讀過一次引導，接著進入單據頁
      const guide = useGuideStore();
      await guide.load();
      guide.guide = retailGuide();
      expect(guideCalls()).toBe(1);
      now.mockReturnValue(1_000_500);
      await router.push("/erp/purchasing/orders/abc");
      await flush();
      expect(guideCalls()).toBe(1);
      // 過了一段時間（例如背景匯入完成）再換頁：重新讀取
      now.mockReturnValue(1_000_000 + NAVIGATE_FRESH_MS + 1);
      await router.push("/erp/items");
      await flush();
      expect(guideCalls()).toBe(2);
    } finally {
      now.mockRestore();
    }
  });

  /** 製造範本走「完成一張工單」：已下達工單、已進貨原料，目前在完工入庫。 */
  function manufacturingGuide(): Guide {
    return {
      mode: "guided",
      stage: "flow",
      flow: "work-order",
      available_flows: [
        { id: "customer-order", title: "完成一張公司客戶訂單", modules: ["inventory", "sales"] },
        { id: "work-order", title: "完成一張工單", modules: ["inventory", "purchasing", "manufacturing"] },
      ],
      steps: [
        step("workspace", "setup", null, null, true),
        step("item", "setup", "inventory", "erp-items", true),
        step("bom", "setup", "manufacturing", "erp-mfg-boms", true),
        step("wo", "flow", "manufacturing", "erp-mfg-work-orders", true),
        step("material-receipt", "flow", "purchasing", "erp-pur-receipts", true),
        step("fg", "flow", "manufacturing", "erp-mfg-fg-receipts", false),
      ],
      current: "fg",
      setup_total: 3,
      setup_done: 3,
      flow_total: 3,
      flow_done: 2,
      cost_close_hint: false,
    };
  }

  it("manufacturing flow step links to work orders", async () => {
    const { wrapper } = await mountProduction(ProductionHomePage, "/overview");
    useGuideStore().guide = manufacturingGuide();
    await flush();
    const link = (id: string) => wrapper.get(`[data-testid=guide-step-${id}] [data-testid=guide-step-link]`).attributes("href");
    expect(link("bom")).toBe("/erp/manufacturing/boms");
    expect(link("wo")).toBe("/erp/manufacturing/work-orders");
    expect(link("material-receipt")).toBe("/erp/purchasing/receipts");
    expect(link("fg")).toBe("/erp/manufacturing/fg-receipts");
    expect(wrapper.get("[data-testid=guide-step-fg]").attributes("aria-current")).toBe("step");
  });

  it("manufacturing guide bar treats an fg receipt page as the step page", async () => {
    const { wrapper } = await mountProduction(GuideBar, "/erp/manufacturing/fg-receipts/abc");
    useGuideStore().guide = manufacturingGuide();
    await flush();
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("第 3 步／共 3 步：步驟標題-fg");
    expect(wrapper.find("[data-testid=guide-return]").exists()).toBe(false);
  });

  it("production choose stage lists flows", async () => {
    const { wrapper } = await mountProduction(ProductionHomePage, "/overview");
    useGuideStore().guide = { ...retailGuide(), stage: "choose", flow: null, current: null, cost_close_hint: false };
    await flush();
    const flows = wrapper.get("[data-testid=guide-flows]");
    expect(flows.findAll("button").map((b) => b.text())).toEqual(["完成一次進貨與門市銷售", "完成一張公司客戶訂單"]);
    expect(wrapper.find("[data-testid=cost-close-hint]").exists()).toBe(false);
  });

  /** 開店設定完成、選了「開通電子發票」：賣方資料已填，目前在「填入測試金鑰」。 */
  function einvoiceGuide(): Guide {
    return {
      ...retailGuide(),
      flow: "einvoice-setup",
      available_flows: [
        ...retailGuide().available_flows,
        { id: "einvoice-setup", title: "開通電子發票", modules: ["einvoice"] },
      ],
      steps: [
        step("workspace", "setup", null, null, true),
        step("item", "setup", "inventory", "erp-items", true),
        step("seller", "flow", "einvoice", "erp-einv-setup", true),
        step("credentials", "flow", "einvoice", "erp-einv-setup", false),
        step("tracks", "flow", "einvoice", "erp-einv-setup", false),
        step("trial", "flow", "einvoice", "erp-einv-setup", false),
        step("live", "flow", "einvoice", "erp-einv-setup", false),
      ],
      current: "credentials",
      setup_total: 2,
      setup_done: 2,
      flow_total: 5,
      flow_done: 1,
      cost_close_hint: false,
    };
  }

  it("einvoice flow links to wizard step", async () => {
    const { wrapper } = await mountProduction(ProductionHomePage, "/overview");
    useWorkspaceStore().companyView!.modules = ["inventory", "purchasing", "sales", "retail", "crm", "einvoice"];
    useGuideStore().guide = einvoiceGuide();
    await flush();
    const link = (id: string) => wrapper.get(`[data-testid=guide-step-${id}] [data-testid=guide-step-link]`).attributes("href");
    // 五步都在電子發票設定精靈完成
    for (const id of ["seller", "credentials", "tracks", "trial", "live"]) expect(link(id)).toBe("/erp/einvoice/setup");
    expect(wrapper.get("[data-testid=guide-step-credentials]").attributes("aria-current")).toBe("step");
    expect(wrapper.get("[data-testid=production-guide]").text()).toContain("新手引導：開通電子發票");
  });

  it("einvoice guide bar on the wizard page is the current step", async () => {
    const { wrapper } = await mountProduction(GuideBar, "/erp/einvoice/setup");
    useGuideStore().guide = einvoiceGuide();
    await flush();
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("第 2 步／共 5 步：步驟標題-credentials");
    expect(wrapper.find("[data-testid=guide-return]").exists()).toBe(false);
  });

  /** 選了「連接第一個銷售通路」（子專案 5）：通路帳號已建立，目前在「收進第一張平台訂單」。 */
  function channelGuide(): Guide {
    return {
      ...retailGuide(),
      flow: "channel-connect",
      available_flows: [
        ...retailGuide().available_flows,
        { id: "channel-connect", title: "連接第一個銷售通路", modules: ["channels"] },
      ],
      steps: [
        step("workspace", "setup", null, null, true),
        step("item", "setup", "inventory", "erp-items", true),
        step("account", "flow", "sales", "erp-channel-connect", true),
        step("first-order", "flow", "channels", "erp-channels", false),
      ],
      current: "first-order",
      setup_total: 2,
      setup_done: 2,
      flow_total: 2,
      flow_done: 1,
      cost_close_hint: false,
    };
  }

  it("channel flow links to channels page", async () => {
    const { wrapper } = await mountProduction(ProductionHomePage, "/overview");
    useWorkspaceStore().companyView!.modules = ["inventory", "purchasing", "sales", "retail", "crm", "channels"];
    useGuideStore().guide = channelGuide();
    await flush();
    const link = (id: string) => wrapper.get(`[data-testid=guide-step-${id}] [data-testid=guide-step-link]`).attributes("href");
    // 新增通路帳號連到連線精靈，第一張訂單連到通路頁（拖放報表的地方）
    expect(link("account")).toBe("/erp/channels/connect");
    expect(link("first-order")).toBe("/erp/channels");
    expect(wrapper.get("[data-testid=guide-step-first-order]").attributes("aria-current")).toBe("step");
    expect(wrapper.get("[data-testid=production-guide]").text()).toContain("新手引導：連接第一個銷售通路");
  });

  it("channel guide bar on the channels page is the current step", async () => {
    const { wrapper } = await mountProduction(GuideBar, "/erp/channels");
    useGuideStore().guide = channelGuide();
    await flush();
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("第 2 步／共 2 步：步驟標題-first-order");
  });

  /** 啟用會計的零售公司：進銷存設定已完成，目前在會計的「新增第一個銀行帳戶」。 */
  function accountingGuide(): Guide {
    return {
      ...retailGuide(),
      stage: "setup",
      flow: null,
      steps: [
        step("workspace", "setup", null, null, true),
        step("supplier", "setup", "purchasing", "erp-suppliers", true),
        step("acc_bank", "setup", "accounting", "erp-acc-bank-accounts", false),
        step("acc_opening", "setup", "accounting", "erp-acc-opening", false),
      ],
      current: "acc_bank",
      setup_total: 4,
      setup_done: 2,
      flow_total: 0,
      flow_done: 0,
      cost_close_hint: false,
    };
  }

  it("accounting setup steps link to pages", async () => {
    const { wrapper } = await mountProduction(ProductionHomePage, "/overview");
    useWorkspaceStore().companyView!.modules = ["inventory", "purchasing", "sales", "retail", "crm", "accounting"];
    useGuideStore().guide = accountingGuide();
    await flush();
    const link = (id: string) => wrapper.get(`[data-testid=guide-step-${id}] [data-testid=guide-step-link]`).attributes("href");
    expect(link("acc_bank")).toBe("/erp/accounting/bank-accounts");
    expect(link("acc_opening")).toBe("/erp/accounting/opening");
    expect(wrapper.get("[data-testid=guide-step-acc_bank]").attributes("aria-current")).toBe("step");
    // 步驟標題照後端給的文字顯示
    expect(wrapper.get("[data-testid=guide-step-acc_opening]").text()).toContain("步驟標題-acc_opening");
  });

  it("accounting guide bar on the bank accounts page is the current step", async () => {
    const { wrapper } = await mountProduction(GuideBar, "/erp/accounting/bank-accounts");
    useGuideStore().guide = accountingGuide();
    await flush();
    expect(wrapper.get("[data-testid=guide-bar]").text()).toContain("第 3 步／共 4 步：步驟標題-acc_bank");
    expect(wrapper.find("[data-testid=guide-return]").exists()).toBe(false);
  });
});
