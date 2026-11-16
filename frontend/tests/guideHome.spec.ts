import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createMemoryHistory, createRouter } from "vue-router";
import { setSession } from "../src/api/client";
import type { Guide, GuideStepView } from "../src/api/types";
import BuildWizard from "../src/modules/build/BuildWizard.vue";
import OverviewPage from "../src/modules/overview/OverviewPage.vue";
import SettingsPage from "../src/modules/settings/SettingsPage.vue";
import { useGuideStore } from "../src/stores/guide";
import { useWorkspaceStore } from "../src/stores/workspace";
import { json } from "./overviewHarness";
import { flush, workspace } from "./pageHarness";

beforeEach(() => window.sessionStorage.clear());
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
  window.sessionStorage.clear();
});

function step(id: string, stage: "setup" | "flow", module: string | null, kind: string | null, done: boolean): GuideStepView {
  return { id, stage, title: `步驟標題-${id}`, body: `步驟說明-${id}`, module, kind, done };
}

const SETUP_STEPS = (doneCount: number) =>
  [
    step("workspace", "setup", null, null, false),
    step("customer", "setup", "crm", "customer", false),
    step("fund-business", "setup", "wallets", "wallet", false),
    step("receive", "setup", "inventory", "product", false),
    step("buyer", "setup", "wallets", "wallet", false),
  ].map((s, i) => ({ ...s, done: i < doneCount }));

const FLOWS = [
  { id: "sales", title: "完成一筆銷售", modules: ["inventory", "wallets", "sales"] },
  { id: "service", title: "完成一件服務案", modules: ["crm", "services"] },
];

/** 第一段五步，前兩步完成，目前在「充值」。 */
function setupGuide(over: Partial<Guide> = {}): Guide {
  return {
    mode: "guided",
    stage: "setup",
    flow: null,
    available_flows: FLOWS,
    steps: SETUP_STEPS(2),
    current: "fund-business",
    setup_total: 5,
    setup_done: 2,
    flow_total: 0,
    flow_done: 0,
    ...over,
  };
}

function chooseGuide(): Guide {
  return setupGuide({ stage: "choose", steps: SETUP_STEPS(5), current: null, setup_done: 5 });
}

function flowGuide(): Guide {
  return setupGuide({
    stage: "flow",
    flow: "sales",
    steps: [...SETUP_STEPS(5), step("order", "flow", "sales", "order", true), step("pay", "flow", "sales", "order", false), step("ship", "flow", "sales", "order", false)],
    current: "pay",
    setup_done: 5,
    flow_total: 3,
    flow_done: 1,
  });
}

function doneGuide(): Guide {
  return setupGuide({
    stage: "done",
    flow: "sales",
    steps: [...SETUP_STEPS(5), step("order", "flow", "sales", "order", true), step("pay", "flow", "sales", "order", true)],
    current: null,
    setup_done: 5,
    flow_total: 2,
    flow_done: 2,
  });
}

function fullGuide(): Guide {
  return {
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
}

type Responder = (url: string, init?: RequestInit) => Response | null;

/** POST 依路徑回傳下一個引導狀態；其他讀取回 404（首頁的附屬卡片讀不到時會自行隱藏）。 */
function stubFetch(posts: Record<string, Guide>, extra?: Responder) {
  const calls: string[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    calls.push(`${method} ${url}`);
    const custom = extra?.(url, init);
    if (custom) return custom;
    if (method === "POST" && posts[url]) return json(200, posts[url]);
    return json(404, { error: { code: "not_found", message: "找不到資源" } });
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

async function mountPage(path: string, guide: Guide | null) {
  setActivePinia(createPinia());
  setSession({ csrf: "c", version: 7 });
  const store = useWorkspaceStore();
  store.view = { workspace: workspace(), csrf: "c", version: 7 };
  store.loaded = true;
  const g = useGuideStore();
  g.guide = guide;
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/overview", component: OverviewPage },
      { path: "/settings", component: SettingsPage },
      { path: "/build", component: BuildWizard },
      { path: "/:rest(.*)*", component: { render: () => null } },
    ],
  });
  await router.push(path);
  await router.isReady();
  const Host = { template: "<RouterView />" };
  const wrapper = mount(Host, { global: { plugins: [router], stubs: { teleport: true } }, attachTo: document.body });
  await flush();
  return { wrapper, router, store, g };
}

/** 引導模式下不應出現的完整首頁區塊。 */
const FULL_ONLY = [
  "first-run-guide",
  "first-run-reopen",
  "role-center",
  "pinned-records",
  "work-queue",
  "learning-path-count",
  "module-tile",
  "metric-customers",
];

function expectNoFullOverview(wrapper: ReturnType<typeof mount>) {
  for (const id of FULL_ONLY) expect(wrapper.find(`[data-testid=${id}]`).exists(), id).toBe(false);
  const text = wrapper.text();
  for (const phrase of ["待處理工作", "日常工作台", "釘選紀錄", "流程教學", "沉浸教學", "搜尋"]) {
    expect(text, phrase).not.toContain(phrase);
  }
}

describe("guide home", () => {
  it("guided overview shows only current step card and stage progress", async () => {
    stubFetch({});
    const { wrapper, router } = await mountPage("/overview", setupGuide());
    expect(wrapper.find("[data-testid=guide-home]").exists()).toBe(true);
    expectNoFullOverview(wrapper);

    const progress = wrapper.findAll("[data-testid=guide-progress]");
    expect(progress).toHaveLength(1);
    // 進度標明「已完成」幾步，不會與步驟卡片的「第 3 步」混淆。
    expect(progress[0].text()).toContain("開店設定・已完成");
    expect(progress[0].text()).toContain("2／5");
    expect(progress[0].find("[aria-current=step]").text()).toContain("步驟標題-fund-business");

    const cards = wrapper.findAll("[data-testid=guide-step-card]");
    expect(cards).toHaveLength(1);
    expect(cards[0].text()).toContain("第 3 步／共 5 步");
    expect(cards[0].text()).toContain("步驟標題-fund-business");
    expect(cards[0].text()).toContain("步驟說明-fund-business");
    const go = cards[0].get("[data-testid=guide-step-go]");
    expect(go.attributes("href")).toBe("/m/wallets");
    await go.trigger("click");
    await flush();
    expect(router.currentRoute.value.path).toBe("/m/wallets");
  });

  it("flow stage progress uses the chosen flow title", async () => {
    stubFetch({});
    const { wrapper } = await mountPage("/overview", flowGuide());
    const progress = wrapper.get("[data-testid=guide-progress]");
    expect(progress.text()).toContain("完成一筆銷售・已完成");
    expect(progress.text()).toContain("1／3");
    expect(progress.text()).not.toContain("開店設定");
    expect(wrapper.get("[data-testid=guide-step-card]").text()).toContain("第 2 步／共 3 步");
    expect(wrapper.get("[data-testid=guide-step-card]").text()).toContain("步驟標題-pay");
    expectNoFullOverview(wrapper);
  });

  it("choose stage shows flow picker", async () => {
    const calls = stubFetch({ "/api/v1/guide/flow": flowGuide() });
    const { wrapper, g } = await mountPage("/overview", chooseGuide());
    const options = wrapper.findAll("[data-testid=flow-option]");
    expect(options.map((o) => o.text())).toEqual([expect.stringContaining("完成一筆銷售"), expect.stringContaining("完成一件服務案")]);
    expect(wrapper.find("[data-testid=guide-step-card]").exists()).toBe(false);
    expectNoFullOverview(wrapper);

    const chooseFlow = vi.spyOn(g, "chooseFlow");
    await options[0].trigger("click");
    await flush();
    expect(chooseFlow).toHaveBeenCalledWith("sales");
    expect(calls).toContain("POST /api/v1/guide/flow");
    // 選定後不重新整理即換成第二段的進度與步驟卡片。
    expect(wrapper.find("[data-testid=flow-picker]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=guide-progress]").text()).toContain("完成一筆銷售");
    expect(wrapper.get("[data-testid=guide-step-card]").text()).toContain("步驟標題-pay");
    // FlowPicker 卸載後焦點不能掉回 body，並以 aria-live 宣告新狀態。
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement?.textContent).toContain("步驟標題-pay");
    expect(wrapper.get("[data-testid=guide-status]").attributes("aria-live")).toBe("polite");
    expect(wrapper.get("[data-testid=guide-status]").text()).toContain("完成一筆銷售");
  });

  it("step without its own page shows a hint instead of an action", async () => {
    stubFetch({});
    const g = setupGuide({
      steps: [...SETUP_STEPS(2).slice(0, 2), step("bom", "setup", "manufacturing", "bom", false)],
      current: "bom",
      setup_total: 3,
    });
    const { wrapper } = await mountPage("/overview", g);
    const card = wrapper.get("[data-testid=guide-step-card]");
    expect(card.find("[data-testid=guide-step-go]").exists()).toBe(false);
    expect(card.get("[data-testid=guide-step-hint]").text()).toContain("跳過引導");
  });

  it("setup complete message", async () => {
    stubFetch({});
    let h = await mountPage("/overview", setupGuide());
    expect(h.wrapper.find("[data-testid=guide-setup-complete]").exists()).toBe(false);
    h.wrapper.unmount();

    h = await mountPage("/overview", chooseGuide());
    expect(h.wrapper.get("[data-testid=guide-setup-complete]").text()).toContain("開店設定完成");
    h.wrapper.unmount();

    h = await mountPage("/overview", flowGuide());
    expect(h.wrapper.get("[data-testid=guide-setup-complete]").text()).toContain("開店設定完成");
  });

  it("done stage unlocks automatically and shows the completion card once", async () => {
    const calls = stubFetch({ "/api/v1/guide/finish": fullGuide() });
    const { wrapper, g, router } = await mountPage("/overview", doneGuide());
    await flush();
    // 不需要按任何按鈕：讀到 done 就自動送出一次 finish。
    expect(calls.filter((c) => c === "POST /api/v1/guide/finish")).toHaveLength(1);
    expect(g.active).toBe(false);
    expect(wrapper.find("[data-testid=guide-home]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=guide-finish-unlock]").exists()).toBe(false);
    expect(document.body.textContent).not.toContain("進入完整模式");

    // 完整首頁：完成卡片加上原本的各區塊。
    const card = wrapper.get("[data-testid=guide-complete]");
    expect(card.text()).toContain("你完成了一筆完整交易");
    expect(card.text()).not.toContain("開店設定完成");
    const report = card.get("[data-testid=guide-reports]");
    expect(report.text()).toContain("查看模擬報表");
    expect(report.attributes("href")).toBe("/reports");
    for (const id of ["role-center", "pinned-records", "work-queue"]) {
      expect(wrapper.find(`[data-testid=${id}]`).exists(), id).toBe(true);
    }
    expect(router.currentRoute.value.path).toBe("/overview");

    // 關閉後不再出現，也不會再送 finish。
    await card.get("[data-testid=guide-complete-dismiss]").trigger("click");
    await flush();
    expect(wrapper.find("[data-testid=guide-complete]").exists()).toBe(false);
    expect(g.completion).toBeNull();
    expect(calls.filter((c) => c === "POST /api/v1/guide/finish")).toHaveLength(1);
  });

  it("done stage without a flow only claims setup complete", async () => {
    stubFetch({ "/api/v1/guide/finish": fullGuide() });
    const { wrapper } = await mountPage(
      "/overview",
      setupGuide({ stage: "done", available_flows: [], steps: SETUP_STEPS(5), current: null, setup_done: 5 }),
    );
    await flush();
    const card = wrapper.get("[data-testid=guide-complete]");
    expect(card.text()).toContain("開店設定完成");
    expect(card.text()).not.toContain("完整交易");
    expect(card.find("[data-testid=guide-reports]").exists()).toBe(true);
  });

  it("finish failure keeps the guide, does not loop, and offers a retry", async () => {
    let finishStatus = 409;
    const calls = stubFetch({}, (url, init) =>
      init?.method === "POST" && url === "/api/v1/guide/finish"
        ? finishStatus === 409
          ? json(409, { error: { code: "guide_incomplete", message: "引導尚未完成" } })
          : json(200, fullGuide())
        : url === "/api/v1/guide"
          ? json(200, doneGuide())
          : null,
    );
    const { wrapper, g } = await mountPage("/overview", doneGuide());
    await flush();
    await flush();
    // 409 後重新讀取仍是 done：維持目前狀態，不再自動重送。
    expect(calls.filter((c) => c === "POST /api/v1/guide/finish")).toHaveLength(1);
    expect(g.active).toBe(true);
    expect(g.completion).toBeNull();
    expect(wrapper.find("[data-testid=guide-home]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=guide-error]").text()).toContain("引導尚未完成");
    const card = wrapper.get("[data-testid=guide-finish]");
    expect(card.text()).toContain("你完成了一筆完整交易");
    expect(card.find("[data-testid=guide-finish-unlock]").exists()).toBe(false);

    finishStatus = 200;
    await card.get("[data-testid=guide-finish-retry]").trigger("click");
    await vi.waitFor(() => expect(calls.filter((c) => c === "POST /api/v1/guide/finish")).toHaveLength(2), { timeout: 4000 });
    await flush();
    expect(wrapper.get("[data-testid=guide-complete]").text()).toContain("你完成了一筆完整交易");
  });

  it("full mode keeps the current overview unchanged", async () => {
    stubFetch({});
    const plain = await mountPage("/overview", null);
    const expected = plain.wrapper.html();
    expect(plain.wrapper.find("[data-testid=guide-home]").exists()).toBe(false);
    for (const id of ["role-center", "pinned-records", "work-queue"]) {
      expect(plain.wrapper.find(`[data-testid=${id}]`).exists(), id).toBe(true);
    }
    plain.wrapper.unmount();
    document.body.innerHTML = "";

    const full = await mountPage("/overview", fullGuide());
    expect(full.wrapper.html()).toBe(expected);
    // 完整首頁的各區塊都要在（教學數需展開才讀取、收合鈕只在隱藏上手引導時出現，不列入）。
    for (const id of FULL_ONLY.filter((x) => x !== "first-run-reopen" && x !== "learning-path-count")) {
      expect(full.wrapper.find(`[data-testid=${id}]`).exists(), id).toBe(true);
    }
    expect(full.wrapper.findAll("[data-testid=module-tile]")).toHaveLength(5);
  });
});

describe("guide skip and restart", () => {
  it("skip from wizard and restart from settings", async () => {
    // 建置精靈完成後落在引導首頁：可直接跳過。
    const calls = stubFetch({ "/api/v1/guide/skip": fullGuide(), "/api/v1/guide/restart": setupGuide() });
    let h = await mountPage("/overview", setupGuide({ steps: SETUP_STEPS(1), current: "customer", setup_done: 1 }));
    const skip = vi.spyOn(h.g, "skip");
    await h.wrapper.get("[data-testid=guide-skip]").trigger("click");
    await flush();
    expect(skip).toHaveBeenCalledTimes(1);
    expect(calls).toContain("POST /api/v1/guide/skip");
    expect(h.wrapper.find("[data-testid=guide-home]").exists()).toBe(false);
    expect(h.wrapper.find("[data-testid=role-center]").exists()).toBe(true);
    h.wrapper.unmount();

    // 建置精靈頁（已有工作區）在引導模式下也提供跳過。
    h = await mountPage("/build", setupGuide());
    const wizardSkip = vi.spyOn(h.g, "skip");
    expect(h.wrapper.get("[data-testid=guide-skip]").text()).toContain("跳過引導，直接使用完整功能");
    await h.wrapper.get("[data-testid=guide-skip]").trigger("click");
    await flush();
    expect(wizardSkip).toHaveBeenCalledTimes(1);
    expect(h.wrapper.find("[data-testid=guide-skip]").exists()).toBe(false);
    h.wrapper.unmount();

    // 完整模式的建置精靈不顯示跳過。
    h = await mountPage("/build", fullGuide());
    expect(h.wrapper.find("[data-testid=guide-skip]").exists()).toBe(false);
    h.wrapper.unmount();

    // 設定頁重新開啟引導：之後首頁回到引導狀態。
    h = await mountPage("/settings", fullGuide());
    const restart = vi.spyOn(h.g, "restart");
    const btn = h.wrapper.get("[data-testid=guide-restart]");
    expect(btn.text()).toContain("重新開啟引導");
    await btn.trigger("click");
    await flush();
    expect(restart).toHaveBeenCalledTimes(1);
    expect(calls).toContain("POST /api/v1/guide/restart");
    expect(h.router.currentRoute.value.path).toBe("/overview");
    expect(h.wrapper.find("[data-testid=guide-home]").exists()).toBe(true);
    expect(h.wrapper.find("[data-testid=role-center]").exists()).toBe(false);
  });

  it("settings hides restart while guided or when the guide is unavailable", async () => {
    stubFetch({});
    let h = await mountPage("/settings", setupGuide());
    expect(h.wrapper.find("[data-testid=guide-restart]").exists()).toBe(false);
    const note = h.wrapper.get("[data-testid=guide-settings]").text();
    expect(note).toContain("引導進行中");
    // 不論有沒有可練習的流程都成立的說法，不提「一筆交易」。
    expect(note).toContain("完成引導步驟後會自動開啟完整功能");
    expect(note).not.toContain("一筆交易");
    h.wrapper.unmount();

    h = await mountPage("/settings", null);
    expect(h.wrapper.find("[data-testid=guide-settings]").exists()).toBe(false);
  });
});
