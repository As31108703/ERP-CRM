import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi, waitFor } from "./authHarness";
import { json } from "./overviewHarness";
import { customer, roleView } from "./prodHarness";
import { base, docOut } from "./erpDocHarness";
import "../src/modules/privacy/production/PrivacyRequestsPage.vue";
import { createMemoryHistory } from "vue-router";
import { createAppRouter } from "../src/router";
import LINK_TEMPLATES from "./fixtures/privacy-links.json";

beforeEach(() => {
  resetClient();
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() }));
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const PAGE = "/company/privacy";
const API = "/api/v1/privacy";
const PHONE = "0912345678";
const EXPLAIN = "帳務單據依法要保存，系統會保留單據但遮蔽並限制個人資料，保存期滿自動清除。";
const STOP_USE = "停止利用並遮蔽：…保存期滿自動清除。稽核紀錄中舊的客戶名稱不會改寫。";
/** 後端給的查找方式（R-29）；標籤加上（後端）確認畫面照登、不自己對照。 */
const KEY_KINDS = [
  { value: "email", label: "Email（後端）" },
  { value: "phone", label: "手機（後端）" },
  { value: "tax_id", label: "統一編號（後端）" },
  { value: "member_no", label: "會員編號（後端）" },
  { value: "record_id", label: "紀錄編號（後端）" },
];
const OPTIONS = {
  key_kinds: KEY_KINDS,
  request_kinds: [
    { value: "access", label: "查詢或請求閱覽、複製（後端）" },
    { value: "stop_use", label: "停止蒐集、處理或利用（後端）" },
  ],
  close_statuses: [
    { value: "done", label: "已完成（後端）" },
    { value: "rejected", label: "已拒絕（後端）" },
  ],
  due_days: 30,
  explain: EXPLAIN,
  stop_use_explain: STOP_USE,
  export_note: "已開始下載當事人資料檔，請交給當事人。下載代碼 24 小時內有效（後端）",
};

function request(id: number, over: Record<string, unknown> = {}) {
  return {
    id,
    kind: "stop_use",
    kind_label: "停止蒐集、處理或利用（後端）",
    received_on: "2026-11-01",
    due_on: "2026-12-01",
    days_left: 11,
    status: "open",
    status_label: "處理中（後端）",
    result_note: null,
    row_version: 1,
    ...over,
  };
}

function hit(table: string, id: string, label: string, recordClass: string, link: string | null, display = "王小明") {
  return { source: table, label, target_table: table, target_id: id, display, record_class: recordClass, doc_date: recordClass === "crm" ? null : "2026-10-01", link };
}

const CUSTOMER_HIT = hit("crm_record", "c1", "客戶與聯絡人", "crm", "/m/crm?record=c1");
const MEMBER_HIT = hit("rtl_member", "m1", "會員", "crm", "/erp/retail/members?record=m1");
const ORDERS = ["o1", "o2", "o3", "o4", "o5"].map((id) => hit("sal_order", id, "訂單", "voucher", `/erp/sales/orders/${id}`, `SO-${id}`));
const LOOKUP = {
  hits: [CUSTOMER_HIT, MEMBER_HIT, ...ORDERS],
  plan: {
    erase: [CUSTOMER_HIT, MEMBER_HIT],
    restrict: ORDERS.map((h) => ({ hit: h, clear_after: "2037-01-01", retained_until: "2036-12-31", retained_label: "依法保留至 2036/12/31" })),
    summary: "會立即遮蔽 2 筆客戶關係資料；5 張帳務單據依法保留至 2036/12/31，期間只有老闆、會計、記帳士查帳時看得到，保存期滿自動清除",
  },
};

function ownerView() {
  const v = roleView("owner", undefined, undefined, ["crm", "inventory", "purchasing", "sales", "retail"]);
  return { ...v, permissions: [...v.permissions, "privacy:manage", "company:export"] };
}

function stub(extra: Record<string, unknown> = {}, items: unknown[] = [request(7)]) {
  return stubApi({
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": ownerView(),
    [`${API}/options`]: OPTIONS,
    [`${API}/requests`]: { explain: EXPLAIN, items },
    [`POST ${API}/lookup`]: LOOKUP,
    ...extra,
  });
}

/** 打開請求 7 的處理區，用手機查找。 */
async function lookup(wrapper: Awaited<ReturnType<typeof mountApp>>["wrapper"]) {
  await wrapper.get("[data-testid=privacy-work-7]").trigger("click");
  await settle();
  await wrapper.get("[data-testid=lookup-kind]").setValue("phone");
  await wrapper.get("[data-testid=lookup-value]").setValue(PHONE);
  await wrapper.get("[data-testid=lookup-submit]").trigger("click");
  await settle();
}

/** 瀏覽器儲存裡沒有這個值（查找鍵、完整個資）。 */
function notStored(value: string): void {
  expect(JSON.stringify({ ...window.sessionStorage })).not.toContain(value);
  expect(JSON.stringify({ ...window.localStorage })).not.toContain(value);
}

describe("privacy requests", () => {
  it("lookup has no name option", async () => {
    const fetchMock = stub();
    const { wrapper } = await mountApp(PAGE);
    // 固定的說明照登後端
    expect(wrapper.get("[data-testid=privacy-explain]").text()).toBe(EXPLAIN);
    await lookup(wrapper);
    const options = wrapper.findAll("[data-testid=lookup-kind] option").map((o) => o.text());
    expect(options).toEqual(KEY_KINDS.map((k) => k.label));
    expect(options.some((o) => o.includes("姓名"))).toBe(false);
    // 查找是 POST，查找鍵在 body，不在網址
    const [call] = callsTo(fetchMock, `${API}/lookup`);
    expect(bodyOf(call)).toEqual({ key_kind: "phone", key_value: PHONE });
    expect(fetchMock.mock.calls.every((c) => !String(c[0]).includes(PHONE))).toBe(true);
    expect(header(call, "x-csrf-token")).toBeTruthy();
    notStored(PHONE);
    // 結果依來源分組
    const groups = wrapper.findAll("[data-testid=lookup-group]").map((g) => g.find("h4").text());
    expect(groups).toEqual(["客戶與聯絡人（1 筆）", "會員（1 筆）", "訂單（5 筆）"]);
  });

  it("erase plan lists retained until dates", async () => {
    let erased = false;
    const fetchMock = stub({
      [`${API}/requests`]: () =>
        json(200, { explain: EXPLAIN, items: [request(7, erased ? { result_note: "已遮蔽 2 筆客戶關係資料；5 張帳務單據依法保留至 2036/12/31（後端）" } : {})] }),
      [`POST ${API}/erase`]: () => {
        erased = true;
        return json(200, { result: "7", replayed: false, version: 3, csrf: "csrf-view", receipt: { version: 3 } });
      },
    });
    const { wrapper } = await mountApp(PAGE);
    await lookup(wrapper);
    await wrapper.get("[data-testid=privacy-stop-use]").trigger("click");
    await settle();
    const plan = wrapper.get("[data-testid=erase-plan]");
    expect(plan.get("[data-testid=erase-summary]").text()).toBe(LOOKUP.plan.summary);
    expect(plan.text()).toContain("5 張帳務單據依法保留至 2036/12/31");
    expect(plan.findAll("[data-testid=erase-item]")).toHaveLength(2);
    const retained = plan.findAll("[data-testid=retain-until]").map((r) => r.text());
    expect(retained).toEqual(Array(5).fill("依法保留至 2036/12/31"));
    expect(plan.get("[data-testid=stop-use-explain]").text()).toContain("稽核紀錄中舊的客戶名稱不會改寫");

    // 二次確認：第一下只換成確認按鈕
    await plan.get("[data-testid=erase-start]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/erase`)).toHaveLength(0);
    expect(document.activeElement?.getAttribute("data-testid")).toBe("erase-confirm");
    await wrapper.get("[data-testid=erase-confirm]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, `${API}/erase`);
    expect(bodyOf(call)).toEqual({ request_id: 7, key_kind: "phone", key_value: PHONE });
    expect(wrapper.get("[data-testid=privacy-done]").text()).toContain("5 張帳務單據依法保留至 2036/12/31（後端）");
    // 處理區收起，查找鍵不留在畫面或瀏覽器儲存
    expect(wrapper.find("[data-testid=privacy-work]").exists()).toBe(false);
    notStored(PHONE);
  });

  it("export to the subject and correction links", async () => {
    const fetchMock = stub({
      [`POST ${API}/export`]: { result: "1", reveal: { download_token: "dl-1" }, replayed: false, version: 3, csrf: "csrf-view", receipt: { version: 3 } },
      [`${API}/exports/dl-1`]: () => new Response(new Blob(["xlsx"]), { status: 200 }),
    });
    const { wrapper } = await mountApp(PAGE);
    await lookup(wrapper);
    await wrapper.get("[data-testid=privacy-export]").trigger("click");
    await waitFor(() => callsTo(fetchMock, `${API}/exports/dl-1`, "GET").length === 1);
    expect(bodyOf(callsTo(fetchMock, `${API}/export`)[0])).toEqual({ request_id: 7, key_kind: "phone", key_value: PHONE });
    notStored("dl-1");
    // 下載代碼的期限照登後端的說明
    expect(wrapper.get("[data-testid=privacy-done]").text()).toBe(OPTIONS.export_note);

    await wrapper.get("[data-testid=privacy-correct]").trigger("click");
    await settle();
    const links = wrapper.findAll("[data-testid=privacy-correct-link]").map((a) => a.attributes("href"));
    expect(links).toContain("/m/crm?record=c1");
    expect(links).toContain("/erp/sales/orders/o1");
  });

  it("requests show days left and overdue in red", async () => {
    stub({}, [request(7), request(8, { days_left: -3, due_on: "2026-11-17" }), request(9, { status: "done", status_label: "已完成（後端）", days_left: null, result_note: "已寄出資料（後端）" })]);
    const { wrapper } = await mountApp(PAGE);
    const days = (id: number) => wrapper.get(`[data-testid=privacy-request-${id}] [data-testid=privacy-days]`);
    expect(days(7).text()).toBe("還有 11 天");
    expect(days(7).classes()).not.toContain("priv__overdue");
    expect(days(8).text()).toBe("已逾期 3 天");
    expect(days(8).classes()).toContain("priv__overdue");
    const done = wrapper.get("[data-testid=privacy-request-9]");
    expect(done.text()).toContain("已完成（後端）");
    expect(done.text()).toContain("已寄出資料（後端）");
    expect(done.find("[data-testid=privacy-days]").exists()).toBe(false);
    expect(done.find("[data-testid=privacy-work-9]").exists()).toBe(false);
  });

  it("create request does not keep the key in storage", async () => {
    const fetchMock = stub({ [`POST ${API}/requests`]: { result: "10", replayed: false, version: 3, csrf: "csrf-view", receipt: { version: 3 } } });
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=privacy-create-open]").trigger("click");
    await settle();
    const kinds = wrapper.findAll("[data-testid=privacy-create-key-kind] option").map((o) => o.text());
    expect(kinds).toEqual(KEY_KINDS.map((k) => k.label));
    await wrapper.get("[data-testid=privacy-create-kind]").setValue("stop_use");
    await wrapper.get("[data-testid=privacy-create-note]").setValue("電話回撥確認");
    await wrapper.get("[data-testid=privacy-create-key-kind]").setValue("phone");
    await wrapper.get("[data-testid=privacy-create-key-value]").setValue(PHONE);
    await wrapper.get("[data-testid=privacy-create-submit]").trigger("click");
    await settle();
    const body = bodyOf(callsTo(fetchMock, `${API}/requests`)[0]);
    expect(body).toMatchObject({ kind: "stop_use", verification_note: "電話回撥確認", key_kind: "phone", key_value: PHONE });
    notStored(PHONE);
  });
});

describe("privacy request flow", () => {
  it("switching requests clears the previous subject", async () => {
    stub({}, [request(7), request(8, { kind_label: "刪除（後端）" })]);
    const { wrapper } = await mountApp(PAGE);
    await lookup(wrapper);
    expect(wrapper.findAll("[data-testid=lookup-group]").length).toBeGreaterThan(0);
    await wrapper.get("[data-testid=privacy-work-8]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=privacy-work]").text()).toContain("刪除（後端）");
    expect((wrapper.get("[data-testid=lookup-value]").element as HTMLInputElement).value).toBe("");
    expect(wrapper.findAll("[data-testid=lookup-group]")).toHaveLength(0);
    expect(wrapper.get("[data-testid=privacy-work]").text()).not.toContain("王小明");
    expect(wrapper.find("[data-testid=privacy-export]").exists()).toBe(false);
  });

  it("failed re-lookup invalidates the stop-use plan", async () => {
    let fail = false;
    const fetchMock = stub({
      [`POST ${API}/lookup`]: () => (fail ? json(429, { error: { code: "rate_limited", message: "查找太多次了（後端）" } }) : json(200, LOOKUP)),
    });
    const { wrapper } = await mountApp(PAGE);
    await lookup(wrapper);
    await wrapper.get("[data-testid=privacy-stop-use]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=erase-plan]").exists()).toBe(true);
    fail = true;
    await wrapper.get("[data-testid=lookup-value]").setValue("0922111222");
    await wrapper.get("[data-testid=lookup-submit]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=lookup-error]").text()).toBe("查找太多次了（後端）");
    expect(wrapper.find("[data-testid=erase-plan]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=privacy-stop-use]").exists()).toBe(false);
    expect(callsTo(fetchMock, `${API}/erase`)).toHaveLength(0);
  });

  it("nothing found offers no export or stop-use", async () => {
    stub({ [`POST ${API}/lookup`]: { hits: [], plan: { erase: [], restrict: [], summary: "沒有找到這個人的資料" } } });
    const { wrapper } = await mountApp(PAGE);
    await lookup(wrapper);
    expect(wrapper.find("[data-testid=lookup-empty]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=privacy-nothing]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=privacy-export]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=privacy-stop-use]").exists()).toBe(false);
  });

  it("close request sends status and note and reloads", async () => {
    let closed = false;
    const fetchMock = stub({
      [`${API}/requests`]: () =>
        json(200, { explain: EXPLAIN, items: [closed ? request(7, { status: "rejected", status_label: "已拒絕（後端）", days_left: null, result_note: "無法確認本人" }) : request(7)] }),
      [`POST ${API}/requests/7/close`]: () => {
        closed = true;
        return json(200, { result: "7", replayed: false, version: 3, csrf: "csrf-view", receipt: { version: 3 } });
      },
    });
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=privacy-close-open-7]").trigger("click");
    await settle();
    const statuses = wrapper.findAll("[data-testid=privacy-close-status] option").map((o) => o.text());
    expect(statuses).toEqual(["已完成（後端）", "已拒絕（後端）"]);
    await wrapper.get("[data-testid=privacy-close-status]").setValue("rejected");
    await wrapper.get("[data-testid=privacy-close-7] textarea").setValue(" 無法確認本人 ");
    await wrapper.get("[data-testid=privacy-close-submit]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/requests/7/close`)[0])).toEqual({ status: "rejected", result_note: "無法確認本人" });
    const row = wrapper.get("[data-testid=privacy-request-7]");
    expect(row.text()).toContain("已拒絕（後端）");
    expect(row.text()).toContain("無法確認本人");
    expect(row.find("[data-testid=privacy-work-7]").exists()).toBe(false);
  });

  it("correction link templates resolve to real pages", () => {
    // 與後端 `sources.link_templates()` 相同的清單（後端測試比對這個檔案）
    const router = createAppRouter(createMemoryHistory());
    expect(LINK_TEMPLATES.length).toBeGreaterThan(0);
    for (const template of LINK_TEMPLATES as string[]) {
      const resolved = router.resolve(template.replace("{id}", "11111111-1111-4111-8111-111111111111"));
      expect(resolved.matched.length, template).toBeGreaterThan(0);
      expect(resolved.matched[0].path, template).not.toBe("/:rest(.*)*");
    }
  });

  it("crm correction link opens the record", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": ownerView(),
      "/api/v1/crm/records?collection=customers&limit=50": { items: [], next_cursor: null },
      "/api/v1/crm/records?collection=contacts&limit=50": { items: [], next_cursor: null },
      "/api/v1/crm/records?collection=customers&limit=200": { items: [], next_cursor: null },
      "/api/v1/crm/records/k1": customer("k1", { collection: "contacts", name: "林聯絡", phone: PHONE }),
    });
    const { wrapper } = await mountApp("/m/crm?record=k1");
    expect(wrapper.get("[data-testid=crm-tab-contacts]").attributes("aria-pressed")).toBe("true");
    expect((wrapper.get("[data-testid=crm-field-name]").element as HTMLInputElement).value).toBe("林聯絡");
  });

  it("member correction link opens the member", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": ownerView(),
      "/api/v1/retail/members?limit=50": { items: [], next_cursor: null },
      "/api/v1/retail/members/m1": { id: "m1", member_no: "M001", name: "王會員", phone: PHONE, email: null, birthday: null, joined_on: null, notes: null, archived_at: null, row_version: 1 },
    });
    const { wrapper } = await mountApp("/erp/retail/members?record=m1");
    expect(wrapper.text()).toContain("修改會員");
  });
});

describe("masked values", () => {
  const FIRST = "/api/v1/crm/records?collection=customers&limit=50";

  function crmStub(extra: Record<string, unknown> = {}) {
    return stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("sales"),
      [FIRST]: { items: [customer("c1", { phone: "0912***678", email: "ming@example.com", pii_masked: ["phone"] }), customer("c2", { phone: "02-1234" })], next_cursor: null },
      ...extra,
    });
  }

  it("masked value reveal calls api once", async () => {
    const fetchMock = crmStub({
      "POST /api/v1/privacy/reveal": { result: "c1", reveal: { value: PHONE }, replayed: false, version: 3, csrf: "csrf-view", receipt: { version: 3 } },
    });
    const { wrapper, router } = await mountApp("/m/crm");
    const rows = wrapper.findAll("[data-testid=crm-row]");
    expect(rows[0].get("[data-testid=masked-phone]").text()).toBe("0912***678");
    // 沒有遮罩的值沒有「顯示」按鈕
    expect(rows[1].find("[data-testid=masked-toggle]").exists()).toBe(false);
    const button = rows[0].get("[data-testid=masked-toggle]");
    // 無障礙名稱以看得到的文字開頭（WCAG 2.5.3）：「顯示」＋只給報讀器的「完整電話」
    expect(button.attributes("aria-label")).toBeUndefined();
    expect(button.text()).toBe("顯示完整電話");
    expect(button.get(".sr-only").text()).toBe("完整電話");
    expect(button.attributes("aria-pressed")).toBeUndefined();
    expect(rows[0].get("[data-testid=masked-phone]").attributes("aria-live")).toBe("polite");
    (button.element as HTMLButtonElement).focus();
    await button.trigger("click");
    await button.trigger("click");
    await settle();
    const calls = callsTo(fetchMock, "/api/v1/privacy/reveal");
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ target_kind: "customer", target_id: "c1", field: "phone" });
    expect(wrapper.findAll("[data-testid=crm-row]")[0].get("[data-testid=masked-phone]").text()).toBe(PHONE);
    // 同一個按鈕切換成「隱藏」，焦點留在按鈕上
    const toggle = wrapper.findAll("[data-testid=crm-row]")[0].get("[data-testid=masked-toggle]");
    expect(toggle.text()).toBe("隱藏完整電話");
    expect(toggle.get(".sr-only").text()).toBe("完整電話");
    expect(document.activeElement).toBe(toggle.element);
    // 完整值不寫進瀏覽器儲存，也不進網址
    notStored(PHONE);
    expect(router.currentRoute.value.fullPath).not.toContain(PHONE);
    // 隱藏後回到遮罩值
    await toggle.trigger("click");
    expect(callsTo(fetchMock, "/api/v1/privacy/reveal")).toHaveLength(1);
    expect(wrapper.findAll("[data-testid=crm-row]")[0].get("[data-testid=masked-phone]").text()).toBe("0912***678");
    // 換頁再回來：不沿用完整值
    await router.push("/overview");
    await settle();
    await router.push("/m/crm");
    await settle();
    expect(wrapper.findAll("[data-testid=crm-row]")[0].get("[data-testid=masked-phone]").text()).toBe("0912***678");
  });

  it("restricted reveal shows the backend message", async () => {
    crmStub({
      "POST /api/v1/privacy/reveal": () => json(403, { error: { code: "pii_restricted", message: "這筆資料已依當事人請求限制顯示（後端）" } }),
    });
    const { wrapper } = await mountApp("/m/crm");
    await wrapper.get("[data-testid=masked-toggle]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=masked-error]").text()).toBe("這筆資料已依當事人請求限制顯示（後端）");
    expect(wrapper.get("[data-testid=masked-phone]").text()).toBe("0912***678");
  });

  it("list export announces truncation", async () => {
    const fetchMock = crmStub({
      "/api/v1/crm/customers/export": () =>
        new Response(new Blob(["a,b"]), { status: 200, headers: { "Content-Type": "text/csv", "X-Export-Rows": "5000", "X-Export-Truncated": "1" } }),
    });
    const { wrapper } = await mountApp("/m/crm");
    await wrapper.get("[data-testid=list-export]").trigger("click");
    await waitFor(() => wrapper.find("[data-testid=list-export-truncated]").exists());
    expect(callsTo(fetchMock, "/api/v1/crm/customers/export", "GET")).toHaveLength(1);
    expect(wrapper.get("[data-testid=list-export-truncated]").text()).toBe("只匯出前 5000 筆，還有資料沒有匯出。");
  });
});

describe("order buyer", () => {
  it("masked buyer phone and address reveal on the order", async () => {
    const fetchMock = stubApi(
      base("sales", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", {
          status: "confirmed",
          buyer: { name: "王小明", phone: "0912***678", email: "ming@example.com", address: "臺北市大安區***" },
          pii_masked: ["buyer"],
        }),
        "POST /api/v1/privacy/reveal": { result: "o1", reveal: { value: "臺北市大安區忠孝東路 1 號" }, replayed: false, version: 3, csrf: "csrf-view", receipt: { version: 3 } },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    const buyer = wrapper.get("[data-testid=order-buyer]");
    expect(buyer.text()).toContain("王小明");
    expect(buyer.get("[data-testid='masked-buyer.phone']").text()).toBe("0912***678");
    const reveals = buyer.findAll("[data-testid=masked-toggle]");
    expect(reveals).toHaveLength(2);
    await reveals[1].trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/privacy/reveal")[0])).toEqual({ target_kind: "sales_order", target_id: "o1", field: "buyer.address" });
    expect(wrapper.get("[data-testid='masked-buyer.address']").text()).toBe("臺北市大安區忠孝東路 1 號");
  });

  it("restricted order shows the restriction note", async () => {
    stubApi(base("sales", { "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { status: "confirmed", buyer: { name: null, phone: null }, pii_restricted: true }) }));
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    expect(wrapper.find("[data-testid=order-buyer]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=order-buyer-restricted]").exists()).toBe(true);
  });
});
