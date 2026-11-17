import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { ACC_MODULES, C1, roleView } from "./prodHarness";
import "../src/modules/accounting/production/MonthClosePage.vue";
import "../src/modules/accounting/production/ClosingListPage.vue";

beforeEach(() => {
  resetClient();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/accounting";
const P = "202611";
const PAGE = `${API}/closing/${P}`;

function base(role: Parameters<typeof roleView>[0] = "owner", over: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", ACC_MODULES),
    "/api/v1/erp/options": { item_types: [] },
    ...over,
  };
}

type Step = Record<string, unknown>;
const step = (key: string, title: string, status: string, over: Step = {}): Step => ({
  key,
  title,
  why: `${title}的原因（後端）`,
  status,
  status_label: `${status}（後端）`,
  required: true,
  summary: `${title}的狀況（後端）`,
  reasons: [],
  fix: null,
  ack: null,
  ...over,
});

/** 七步：第 2 步成本結算擋住，第 1 步有業務草稿要勾選「日後處理」。 */
function sevenSteps(over: Record<string, Step> = {}): Step[] {
  return [
    step("documents", "單據與入帳", "warn", {
      reasons: [{ text: "還有 1 張進貨單草稿（後端）", link: "/erp/purchasing/receipts/r9" }],
      fix: { label: "看草稿（後端）", to: "/erp/purchasing/receipts" },
      ack: { label: "本月還有 1 張進貨單草稿，日後再處理（後端）", acknowledged: false, allowed: true },
      ...over.documents,
    }),
    step("cost", "成本結算", "blocked", { fix: { label: "去成本結算（後端）", to: "/erp/costing/close" }, ...over.cost }),
    step("bank", "銀行對帳", "warn", { required: false, ...over.bank }),
    step("payout", "平台撥款", "done", { required: false, ...over.payout }),
    step("input_docs", "進項憑證", "done", { required: false, ...over.input_docs }),
    step("numbers", "數字檢查", "done", { ...over.numbers }),
    step("close", "結帳", "todo", { summary: "本月營收 320,000 元，比上月多 20,000 元（後端）", ...over.close }),
  ];
}

function month(over: Record<string, unknown> = {}) {
  return {
    period: P,
    period_label: "2026 年 11 月（後端）",
    status: "open",
    status_label: "還沒結帳（後端）",
    locked_at: null,
    locked_by_label: null,
    steps: sevenSteps(),
    ready: false,
    actions: [{ verb: "lock", label: "結帳" }],
    ...over,
  };
}

const allDone = () =>
  sevenSteps({
    documents: { status: "done", ack: null, reasons: [] },
    cost: { status: "done" },
    bank: { status: "done" },
    close: { status: "todo" },
  });

describe("month close", () => {
  it("each step explains why and links fix", async () => {
    stubApi(base("owner", { [PAGE]: month() }));
    const { wrapper, router } = await mountApp(`/erp/accounting/closing/${P}`);
    expect(wrapper.get("[data-testid=close-period]").text()).toContain("2026 年 11 月（後端）");
    const steps = sevenSteps();
    expect(wrapper.findAll("[data-testid^=close-steps-step-]")).toHaveLength(7);
    for (const s of steps) {
      expect(wrapper.get(`[data-testid=close-steps-why-${s.key}]`).text()).toContain(String(s.why));
      expect(wrapper.get(`[data-testid=close-steps-status-${s.key}]`).text()).toBe(String(s.status_label));
      expect(wrapper.get(`[data-testid=close-steps-step-${s.key}]`).text()).toContain(String(s.summary));
    }
    // 原因可以點
    const reason = wrapper.get("[data-testid=close-steps-reasons-documents] a");
    expect(reason.text()).toBe("還有 1 張進貨單草稿（後端）");
    expect(reason.attributes("href")).toBe("/erp/purchasing/receipts/r9");
    // 有擋住的步驟：結帳停用
    const lock = wrapper.get("[data-testid=close-lock]");
    expect(lock.text()).toBe("結帳");
    expect(lock.attributes("disabled")).toBeDefined();
    // 「去處理」導向後端的 fix.to
    await wrapper.get("[data-testid=close-steps-fix-cost]").trigger("click");
    await settle();
    expect(router.currentRoute.value.path).toBe("/erp/costing/close");
  });

  it("current month step 8 is a to-do with its reason, not a red failure", async () => {
    // 本月還沒結束：後端給第 8 步 `todo` 並附原因（T13 R1-m1），畫面不標成失敗、結帳仍停用
    const steps = allDone().map((s) =>
      s.key === "close" ? { ...s, status: "todo", status_label: "還沒結帳（後端）", reasons: [{ text: "11 月還沒結束，12 月 1 日起才能結帳（後端）", link: null }] } : s,
    );
    stubApi(base("owner", { [PAGE]: month({ steps, ready: false, actions: [{ verb: "lock", label: "結帳", hint: "還不能結帳：11 月還沒結束（後端）" }] }) }));
    const { wrapper } = await mountApp(`/erp/accounting/closing/${P}`);
    const close = wrapper.get("[data-testid=close-steps-step-close]");
    expect(close.classes()).toContain("is-todo");
    expect(wrapper.find(".acc-wf__step.is-blocked").exists()).toBe(false);
    expect(wrapper.get("[data-testid=close-steps-reasons-close]").text()).toContain("11 月還沒結束，12 月 1 日起才能結帳（後端）");
    expect(wrapper.get("[data-testid=close-lock]").attributes("disabled")).toBeDefined();
  });

  it("draft reasons with a kind link to that kind's list page", async () => {
    stubApi(
      base("owner", {
        [PAGE]: month({
          steps: sevenSteps({
            documents: {
              reasons: [
                { text: "1 張進貨單草稿（後端）", link: null, kind: "pur_receipt" },
                { text: "1 張不認得的單據草稿（後端）", link: null, kind: "no_such_kind" },
                { text: "還有 2 筆入帳失敗（後端）", link: "/erp/accounting/posting-pending", kind: null },
              ],
            },
          }),
        }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/closing/${P}`);
    const list = wrapper.get("[data-testid=close-steps-reasons-documents]");
    const links = list.findAll("a");
    expect(links.map((a) => [a.text(), a.attributes("href")])).toEqual([
      ["1 張進貨單草稿（後端）", "/erp/purchasing/receipts"],
      ["還有 2 筆入帳失敗（後端）", "/erp/accounting/posting-pending"],
    ]);
    // 沒登記的單據種類只顯示文字
    expect(list.text()).toContain("1 張不認得的單據草稿（後端）");
  });

  it("drafts acknowledgement", async () => {
    let acked = false;
    const fetchFn = stubApi(
      base("owner", {
        [PAGE]: () =>
          json(
            200,
            month({
              steps: sevenSteps({
                documents: { ack: { label: "本月還有 1 張進貨單草稿，日後再處理（後端）", acknowledged: acked, allowed: true } },
                cost: { status: "done" },
              }),
              ready: acked,
            }),
          ),
        [`POST ${PAGE}/ack`]: () => {
          acked = true;
          return json(200, { result: null });
        },
        [`POST ${PAGE}/lock`]: () => json(200, { result: null }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/closing/${P}`);
    expect(wrapper.get("[data-testid=close-lock]").attributes("disabled")).toBeDefined();
    const box = wrapper.get("[data-testid=close-ack-documents]");
    expect(wrapper.get("[data-testid=close-ack-label-documents]").text()).toContain("日後處理");
    expect(wrapper.get("[data-testid=close-ack-label-documents]").text()).toContain("本月還有 1 張進貨單草稿，日後再處理（後端）");
    await box.setValue(true);
    await settle();
    const acks = callsTo(fetchFn, `${PAGE}/ack`);
    expect(acks).toHaveLength(1);
    expect(bodyOf(acks[0])).toEqual({ step: "documents" });
    // 重新讀取後：已勾選、結帳可以按
    expect((wrapper.get("[data-testid=close-ack-documents]").element as HTMLInputElement).checked).toBe(true);
    expect(wrapper.get("[data-testid=close-ack-documents]").attributes("disabled")).toBeDefined();
    const lock = wrapper.get("[data-testid=close-lock]");
    expect(lock.attributes("disabled")).toBeUndefined();
    await lock.trigger("click");
    await settle();
    const locks = callsTo(fetchFn, `${PAGE}/lock`);
    expect(locks).toHaveLength(1);
    expect(bodyOf(locks[0])).toEqual({ acknowledge_drafts: true });
  });

  it("close_not_ready reasons clickable", async () => {
    const message = "11 月還不能結帳：還有 2 筆入帳失敗、成本還沒結算。";
    stubApi(
      base("owner", {
        [PAGE]: month({ steps: allDone(), ready: true }),
        [`POST ${PAGE}/lock`]: () =>
          json(409, {
            error: {
              code: "close_not_ready",
              message,
              detail: {
                reasons: [
                  { text: "還有 2 筆入帳失敗", link: "/erp/accounting/posting-pending" },
                  { text: "成本還沒結算", link: "/erp/costing/close" },
                ],
              },
            },
          }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/closing/${P}`);
    await wrapper.get("[data-testid=close-lock]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=close-error-message]").text()).toBe(message);
    const links = wrapper.findAll("[data-testid=close-error-link]");
    expect(links.map((a) => [a.text(), a.attributes("href")])).toEqual([
      ["還有 2 筆入帳失敗", "/erp/accounting/posting-pending"],
      ["成本還沒結算", "/erp/costing/close"],
    ]);
  });

  it("reopen asks reason and vat ack", async () => {
    const hint = "11 月所屬的營業稅期已經申報。我知道 401 已經申報，重開後的變動可能需要更正申報。";
    let reopened = false;
    const fetchFn = stubApi(
      base("bookkeeper", {
        [PAGE]: () =>
          json(
            200,
            reopened
              ? month({ steps: allDone(), ready: true })
              : month({
                  steps: allDone(),
                  status: "locked",
                  status_label: "已結帳（後端）",
                  locked_at: "2026-12-05T10:00:00+08:00",
                  locked_by_label: "記帳士 王小明",
                  ready: false,
                  actions: [{ verb: "reopen", label: "重新開啟" }],
                }),
          ),
        [`POST ${PAGE}/reopen`]: (_url: string, init: RequestInit) => {
          const body = JSON.parse(String(init.body)) as { acknowledge: boolean };
          if (!body.acknowledge) return json(409, { error: { code: "vat_filed_ack_required", message: hint } });
          reopened = true;
          return json(200, { result: null });
        },
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/closing/${P}`);
    expect(wrapper.get("[data-testid=close-locked-by]").text()).toContain("記帳士 王小明");
    expect(wrapper.find("[data-testid=close-lock]").exists()).toBe(false);
    await wrapper.get("[data-testid=close-reopen]").trigger("click");
    // 原因必填：沒填不送
    await wrapper.get("[data-testid=reopen-submit]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, `${PAGE}/reopen`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=reopen-error-message]").text()).toContain("原因");
    // 填原因送出 → 409 要勾選 401 已申報
    await wrapper.get("[data-testid=reopen-reason]").setValue("11 月漏記一筆運費");
    await wrapper.get("[data-testid=reopen-submit]").trigger("click");
    await settle();
    let calls = callsTo(fetchFn, `${PAGE}/reopen`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ reason: "11 月漏記一筆運費", acknowledge: false });
    expect(wrapper.get("[data-testid=reopen-ack-label]").text()).toBe(hint);
    // 沒勾不能再送
    expect(wrapper.get("[data-testid=reopen-submit]").attributes("disabled")).toBeDefined();
    await wrapper.get("[data-testid=reopen-ack]").setValue(true);
    await wrapper.get("[data-testid=reopen-submit]").trigger("click");
    await settle();
    calls = callsTo(fetchFn, `${PAGE}/reopen`);
    expect(calls).toHaveLength(2);
    expect(bodyOf(calls[1])).toEqual({ reason: "11 月漏記一筆運費", acknowledge: true });
    // 重新開啟後：回到可以結帳的狀態
    expect(wrapper.get("[data-testid=close-status]").text()).toBe("還沒結帳（後端）");
    expect(wrapper.find("[data-testid=reopen-panel]").exists()).toBe(false);
  });

  it("closing list links to each month", async () => {
    stubApi(
      base("owner", {
        [`${API}/closing`]: [
          { period: "202610", period_label: "2026 年 10 月（後端）", status: "locked", status_label: "已結帳（後端）", locked_at: "2026-11-05T10:00:00+08:00", locked_by_label: "老闆 陳大文" },
          { period: "202611", period_label: "2026 年 11 月（後端）", status: "open", status_label: "還沒結帳（後端）", locked_at: null, locked_by_label: null },
        ],
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/closing");
    const rows = wrapper.findAll("[data-testid^=closing-row-]");
    expect(rows).toHaveLength(2);
    expect(rows[0].text()).toContain("已結帳（後端）");
    expect(rows[0].text()).toContain("老闆 陳大文");
    expect(rows[1].get("a").attributes("href")).toBe("/erp/accounting/closing/202611");
  });
  it("ack follows backend allowed, failed ack stays unchecked, ready gates lock", async () => {
    const ackStep = (allowed: boolean) => ({ ack: { label: "本月還有 1 張進貨單草稿（後端）", acknowledged: false, allowed } });
    // 不能勾：後端說 allowed false
    stubApi(base("owner", { [PAGE]: month({ steps: sevenSteps({ documents: ackStep(false), cost: { status: "done" } }) }) }));
    let { wrapper } = await mountApp(`/erp/accounting/closing/${P}`);
    expect(wrapper.get("[data-testid=close-ack-documents]").attributes("disabled")).toBeDefined();
    wrapper.unmount();
    document.body.innerHTML = "";

    // 沒有擋住的步驟，但後端 ready false：結帳仍停用；結帳說明來自後端 hint
    resetClient();
    stubApi(base("owner", { [PAGE]: month({ steps: allDone(), ready: false, actions: [{ verb: "lock", label: "結帳", hint: "上個月還沒結帳（後端）" }] }) }));
    ({ wrapper } = await mountApp(`/erp/accounting/closing/${P}`));
    expect(wrapper.get("[data-testid=close-lock]").attributes("disabled")).toBeDefined();
    expect(wrapper.get("[data-testid=close-lock-hint]").text()).toBe("上個月還沒結帳（後端）");
    wrapper.unmount();
    document.body.innerHTML = "";

    // 勾選失敗：顯示後端原文，勾選框回到沒勾
    resetClient();
    stubApi(
      base("owner", {
        [PAGE]: month({ steps: sevenSteps({ documents: ackStep(true), cost: { status: "done" } }) }),
        [`POST ${PAGE}/ack`]: () => json(403, { error: { code: "forbidden", message: "你沒有結帳的權限（後端原文）" } }),
      }),
    );
    ({ wrapper } = await mountApp(`/erp/accounting/closing/${P}`));
    await wrapper.get("[data-testid=close-ack-documents]").setValue(true);
    await settle();
    expect(wrapper.get("[data-testid=close-error-message]").text()).toBe("你沒有結帳的權限（後端原文）");
    expect((wrapper.get("[data-testid=close-ack-documents]").element as HTMLInputElement).checked).toBe(false);
  });
});
