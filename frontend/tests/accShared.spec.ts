import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createMemoryHistory, createRouter } from "vue-router";
import { ApiError } from "../src/api/client";
import type { WorkflowStep } from "../src/api/types";
import MoneyFlow from "../src/modules/accounting/production/components/MoneyFlow.vue";
import PlainError from "../src/modules/accounting/production/components/PlainError.vue";
import WorkflowCard from "../src/modules/accounting/production/components/WorkflowCard.vue";
import { BOOKKEEPING_WORDS, bookkeepingWordsIn } from "../src/modules/accounting/production/components/plainWords";
import { mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { ACC_MODULES, C1, roleView } from "./prodHarness";

beforeEach(() => {
  resetClient();
  window.localStorage.clear();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

function base(role: Parameters<typeof roleView>[0], modules = ACC_MODULES, navOpen: string[] = []) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", modules, navOpen),
    "/api/v1/inventory/items?limit=50": { items: [], next_cursor: null },
  };
}

function testRouter() {
  const Blank = { template: "<div />" };
  return createRouter({ history: createMemoryHistory(), routes: [{ path: "/:rest(.*)*", component: Blank }] });
}

async function navOf(role: Parameters<typeof roleView>[0], modules = ACC_MODULES, navOpen: string[] = []) {
  stubApi(base(role, modules, navOpen));
  const { wrapper } = await mountApp("/erp/items");
  const group = (g: string) => wrapper.find(`[data-testid=nav-group-${g}]`);
  const labels = (g: string) => (group(g).exists() ? group(g).findAll("a").map((a) => a.text()) : []);
  return { wrapper, group, labels };
}

describe("accounting shared", () => {
  it("nav groups by role", async () => {
    // 老闆：收支五項都在，「會計」分組預設收合
    let nav = await navOf("owner");
    expect(nav.labels("money")).toEqual(["收款", "付款", "費用", "欠款", "老闆看板"]);
    const toggle = nav.wrapper.get("[data-testid=nav-group-accounting-toggle]");
    expect(toggle.attributes("aria-expanded")).toBe("false");
    expect(nav.group("accounting").get("ul").classes()).toContain("rail__list--collapsed");
    expect(nav.labels("accounting")).toEqual(["傳票", "入帳待處理", "銀行對帳", "帳簿", "報表", "月結", "傳票確認", "營業稅", "進項發票", "年結", "定期傳票", "年度封存", "科目表", "銀行帳戶", "期初餘額", "會計設定"]);
    // 使用者展開後記在瀏覽器
    await toggle.trigger("click");
    expect(toggle.attributes("aria-expanded")).toBe("true");
    expect(window.localStorage.getItem("erp-nav-open:accounting")).toBe("1");
    nav.wrapper.unmount();
    document.body.innerHTML = "";

    // 記帳士：後端給 nav_open_groups ["accounting"]，「會計」分組預設展開
    resetClient();
    window.localStorage.clear();
    nav = await navOf("bookkeeper", ACC_MODULES, ["accounting"]);
    expect(nav.wrapper.get("[data-testid=nav-group-accounting-toggle]").attributes("aria-expanded")).toBe("true");
    expect(nav.group("accounting").get("ul").classes()).not.toContain("rail__list--collapsed");
    nav.wrapper.unmount();
    document.body.innerHTML = "";

    // 會計：同樣預設展開
    resetClient();
    nav = await navOf("accountant", ACC_MODULES, ["accounting"]);
    expect(nav.wrapper.get("[data-testid=nav-group-accounting-toggle]").attributes("aria-expanded")).toBe("true");
    nav.wrapper.unmount();
    document.body.innerHTML = "";

    // 業務只看到「費用」「欠款」「老闆看板」（看板只有應收、應付兩張，由後端決定），沒有會計分組
    resetClient();
    nav = await navOf("sales");
    expect(nav.labels("money")).toEqual(["費用", "欠款", "老闆看板"]);
    expect(nav.group("accounting").exists()).toBe(false);
    nav.wrapper.unmount();
    document.body.innerHTML = "";

    // 倉管只看到「費用」
    resetClient();
    nav = await navOf("warehouse");
    expect(nav.labels("money")).toEqual(["費用"]);
    expect(nav.group("accounting").exists()).toBe(false);
    nav.wrapper.unmount();
    document.body.innerHTML = "";

    // 會計模組未啟用：兩組都不出現
    resetClient();
    nav = await navOf("owner", ACC_MODULES.filter((m) => m !== "accounting"));
    expect(nav.group("money").exists()).toBe(false);
    expect(nav.group("accounting").exists()).toBe(false);
  });

  it("nav remembers a collapsed group even for bookkeepers", async () => {
    window.localStorage.setItem("erp-nav-open:accounting", "0");
    const nav = await navOf("bookkeeper", ACC_MODULES, ["accounting"]);
    expect(nav.wrapper.get("[data-testid=nav-group-accounting-toggle]").attributes("aria-expanded")).toBe("false");
  });

  it("nav opens exactly the groups the backend lists, whatever the role", async () => {
    // 老闆不在舊的角色清單裡，但後端說要展開「會計」：照後端
    let nav = await navOf("owner", ACC_MODULES, ["accounting"]);
    expect(nav.wrapper.get("[data-testid=nav-group-accounting-toggle]").attributes("aria-expanded")).toBe("true");
    expect(nav.group("accounting").get("ul").classes()).not.toContain("rail__list--collapsed");
    nav.wrapper.unmount();
    document.body.innerHTML = "";

    // 記帳士但後端沒列：預設收合，不看角色鍵
    resetClient();
    nav = await navOf("bookkeeper", ACC_MODULES, []);
    expect(nav.wrapper.get("[data-testid=nav-group-accounting-toggle]").attributes("aria-expanded")).toBe("false");
    expect(nav.group("accounting").get("ul").classes()).toContain("rail__list--collapsed");
  });

  it("plain error shows message and links", async () => {
    const router = testRouter();
    const message = "這個月還不能結帳：還有入帳失敗的事件要處理。請先到「入帳待處理」處理完再結帳。";
    const error = new ApiError(409, "close_not_ready", message, null, {
      reasons: [{ text: "還有 2 筆入帳失敗", link: "/erp/accounting/posting-pending" }],
    });
    const wrapper = mount(PlainError, { props: { error }, global: { plugins: [router] } });
    await router.isReady();
    expect(wrapper.get("[data-testid=plain-error-message]").text()).toBe(message);
    const links = wrapper.findAll("[data-testid=plain-error-link]");
    expect(links).toHaveLength(1);
    expect(links[0].text()).toBe("還有 2 筆入帳失敗");
    expect(links[0].attributes("href")).toBe("/erp/accounting/posting-pending");
    // detail.links 同樣顯示為連結；站外網址只顯示文字
    await wrapper.setProps({
      error: new ApiError(409, "account_role_missing", "系統找不到『應收帳款』要記在哪個科目。", null, {
        links: [
          { label: "到科目表", to: "/erp/accounting/accounts" },
          { label: "外部網站", to: "https://example.com" },
        ],
      }),
    });
    const after = wrapper.findAll("[data-testid=plain-error-link]");
    expect(after.map((l) => l.attributes("href"))).toEqual(["/erp/accounting/accounts"]);
    expect(wrapper.text()).toContain("外部網站");
    // 業務單據的連結：後端給種類與 id，網址照 DOC_PATHS 組出；沒登記的種類只顯示文字
    await wrapper.setProps({
      error: new ApiError(409, "auto_voucher_reverse_blocked", "這張傳票是 SH-202611-0012 自動產生的。", null, {
        links: [
          { label: "出貨單 SH-202611-0012", kind: "sal_shipment", id: "s-1", to: null },
          { label: "不認得的單據", kind: "nope", id: "x-1", to: null },
        ],
      }),
    });
    const docs = wrapper.findAll("[data-testid=plain-error-link]");
    expect(docs.map((l) => l.attributes("href"))).toEqual(["/erp/sales/shipments/s-1"]);
    expect(wrapper.text()).toContain("不認得的單據");
    // 原因只帶單據種類（月結沒通過的業務草稿）：和工作流程卡片一樣連到那種單據的清單頁
    await wrapper.setProps({
      error: new ApiError(409, "close_not_ready", "這個月還不能結帳（後端原文）", null, {
        reasons: [
          { text: "還有 1 張出貨單草稿", kind: "sal_shipment" },
          { text: "還有 1 張不認得的草稿", kind: "nope" },
        ],
      }),
    });
    const kinds = wrapper.findAll("[data-testid=plain-error-link]");
    expect(kinds.map((l) => [l.text(), l.attributes("href")])).toEqual([["還有 1 張出貨單草稿", "/erp/sales/shipments"]]);
    expect(wrapper.text()).toContain("還有 1 張不認得的草稿");
    await wrapper.setProps({ error: null });
    expect(wrapper.find("[data-testid=plain-error]").exists()).toBe(false);
  });

  it("money flow sentence", () => {
    const wrapper = mount(MoneyFlow, {
      props: { flow: { effect: "好客商行欠我們 10,500 元", because: ["賣了貨 10,000 元", "代收營業稅 500 元"] } },
    });
    expect(wrapper.get("[data-testid=money-flow]").text()).toBe("好客商行欠我們 10,500 元 ← 因為賣了貨 10,000 元、代收營業稅 500 元");
    expect(bookkeepingWordsIn(wrapper.text())).toEqual([]);
  });

  it("workflow card why and go-fix", async () => {
    const router = testRouter();
    await router.push("/erp/accounting/closing");
    const steps: WorkflowStep[] = [
      { key: "posting", title: "入帳完成", why: "每筆業務單據都要變成傳票，報表才會對。", status: "blocked", status_label: "卡住了（後端）", required: true, summary: "還有 2 筆入帳失敗", fix: { label: "入帳待處理", to: "/erp/accounting/posting-pending" } },
      { key: "bank", title: "銀行對帳", why: "確認帳上的錢和銀行裡的一樣。", status: "warn", status_label: "要留意（後端）", required: false, summary: "有 1 筆還沒對上", fix: { label: "銀行對帳", to: "/erp/accounting/bank" } },
      { key: "cost", title: "成本結算", why: "賣掉的貨要算出成本，才知道賺多少。", status: "done", status_label: "完成（後端）", required: true, summary: "已完成" },
    ];
    const wrapper = mount(WorkflowCard, { props: { title: "11 月月結", steps }, global: { plugins: [router] } });
    for (const s of steps) {
      expect(wrapper.get(`[data-testid=workflow-why-${s.key}]`).text()).toContain(s.why);
      expect(wrapper.get(`[data-testid=workflow-why-${s.key}]`).text()).toContain("為什麼要做");
    }
    // 每步都顯示後端給的目前狀態
    expect(wrapper.get("[data-testid=workflow-status-posting]").text()).toBe("卡住了（後端）");
    expect(wrapper.get("[data-testid=workflow-status-bank]").text()).toBe("要留意（後端）");
    expect(wrapper.get("[data-testid=workflow-status-cost]").text()).toBe("完成（後端）");
    expect(wrapper.get("[data-testid=workflow-step-posting]").text()).toContain("目前狀態：卡住了（後端）");
    // 上方是步驟進度
    expect(wrapper.find("nav.steps").exists()).toBe(true);
    // 完成的步驟沒有「去處理」
    expect(wrapper.find("[data-testid=workflow-fix-cost]").exists()).toBe(false);
    const fix = wrapper.get("[data-testid=workflow-fix-posting]");
    expect(fix.text()).toContain("去處理");
    await fix.trigger("click");
    await settle();
    expect(router.currentRoute.value.fullPath).toBe("/erp/accounting/posting-pending");
  });

  it("bookkeeping words list", () => {
    expect([...BOOKKEEPING_WORDS]).toEqual(["借方", "貸方", "借貸", "分錄", "科目代碼"]);
    expect(bookkeepingWordsIn("這筆是借方")).toEqual(["借方"]);
  });
});
