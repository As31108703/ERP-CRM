import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { einvBase, EINV_PERMS } from "./einvoiceHarness";
import { hold } from "./quiet";
import "../src/modules/einvoice/production/ExternalPage.vue";
import "../src/modules/company/ProductionHomePage.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/einvoice";
const REMINDER = {
  id: "r1",
  label: "mo點折抵",
  amount: 320,
  status: "open",
  request_id: 7,
  source_doc_no: "SET-202611-0001",
  text: "請到 momo 加值中心開立「mo點折抵」320 元的發票，開完後在這裡登錄號碼（後端）",
};

function externalBase(over: Record<string, unknown> = {}) {
  return einvBase({
    [`${API}/platform-reminders?status=open`]: { items: [REMINDER] },
    "/api/v1/imports/einvoice_external/info": { kind: "einvoice_external", label: "外部發票", extensions: [".csv", ".xlsx"], formats_label: "CSV 或 Excel（後端）" },
    ...over,
  });
}

describe("einvoice external invoices", () => {
  it("import wizard kind and manual register with reminder", async () => {
    let registered = false;
    const fetchMock = stubApi(
      externalBase({
        [`${API}/platform-reminders?status=open`]: () => new Response(JSON.stringify({ items: registered ? [] : [REMINDER] }), { status: 200, headers: { "Content-Type": "application/json" } }),
        [`POST ${API}/external`]: () => {
          registered = true;
          return new Response(JSON.stringify({ result: "inv1" }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/external");
    // 檔案匯入走共用的匯入精靈，種類是 einvoice_external
    expect(fetchMock.mock.calls.some((c) => c[0] === "/api/v1/imports/einvoice_external/info")).toBe(true);
    // 兩張登錄表單共用這頁讀的一次選項
    expect(fetchMock.mock.calls.filter((c) => c[0] === "/api/v1/erp/options")).toHaveLength(1);
    expect(wrapper.get("[data-testid=external-import]").text()).toContain("CSV 或 Excel（後端）");

    // 平台提醒：說明照登後端的 text
    const reminder = wrapper.get("[data-testid=reminder-r1]");
    expect(reminder.text()).toContain("請到 momo 加值中心開立「mo點折抵」320 元的發票，開完後在這裡登錄號碼（後端）");
    await reminder.get("[data-testid=reminder-register-r1]").trigger("click");
    await settle();
    const form = wrapper.get("[data-testid=external-reminder-form]");
    // 提醒的表單有自己的測試代號，與下面的單張登錄不重複
    expect(wrapper.findAll("[data-testid=external-no]")).toHaveLength(1);
    expect(wrapper.findAll("[data-testid=reminder-ext-no]")).toHaveLength(1);
    // 預填金額
    expect((form.get("[data-testid=reminder-ext-total]").element as HTMLInputElement).value).toBe("320");
    expect(form.get("[data-testid=reminder-ext-tax-type]").findAll("option").map((o) => o.text())).toEqual(["應稅（後端）", "零稅率（後端）", "免稅（後端）"]);
    // 發票種類照後端選項，預設第一個
    expect(form.get("[data-testid=reminder-ext-kind]").findAll("option").map((o) => o.text())).toEqual(["電子發票（後端）", "三聯式手開（後端）", "二聯式收銀機（後端）"]);
    await form.get("[data-testid=reminder-ext-no]").setValue("ab12345678");
    await form.get("[data-testid=reminder-ext-date]").setValue("2026-11-05");
    await form.get("[data-testid=reminder-ext-buyer]").setValue("12345675");
    await form.get("form").trigger("submit");
    await settle();
    const calls = callsTo(fetchMock, `${API}/external`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({
      invoice_no: "ab12345678",
      invoice_date: "2026-11-05",
      external_kind: "e_invoice",
      tax_type: "taxable",
      total: 320,
      buyer_tax_id: "12345675",
      reminder_id: "r1",
    });
    expect(wrapper.get("[data-testid=external-notice]").text()).toBe("已登錄發票 ab12345678。");
    // 登錄後提醒清單重新讀取，表單收起來
    expect(wrapper.find("[data-testid=external-reminder-form]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=reminder-r1]").exists()).toBe(false);
  });

  it("reminders say loading before the first answer, not empty", async () => {
    let release = () => {};
    const gate = hold(new Promise<void>((r) => (release = r)));
    stubApi(
      externalBase({
        [`${API}/platform-reminders?status=open`]: async () => {
          await gate;
          return new Response(JSON.stringify({ items: [] }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/external");
    expect(wrapper.find("[data-testid=reminders-loading]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=reminders-empty]").exists()).toBe(false);
    release();
    await settle();
    expect(wrapper.find("[data-testid=reminders-loading]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=reminders-empty]").text()).toBe("目前沒有要到平台開立的發票。");
  });

  it("single register zero rated and backend error verbatim", async () => {
    const fetchMock = stubApi(
      externalBase({
        [`POST ${API}/external`]: err(409, "invoice_no_taken", "發票 AB12345678 已經登錄過了（後端）"),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/external");
    const form = wrapper.get("[data-testid=external-form]");
    await form.get("[data-testid=external-no]").setValue("AB12345678");
    await form.get("[data-testid=external-date]").setValue("2026-11-05");
    await form.get("[data-testid=external-kind]").setValue("triplicate");
    await form.get("[data-testid=external-tax-type]").setValue("zero_rated");
    await form.get("[data-testid=external-total]").setValue("5000");
    await settle();
    expect(form.get("[data-testid=external-zero-reason]").findAll("option").map((o) => o.text())).toEqual(["（請選擇）", "外銷貨物（後端）", "與外銷有關之勞務（後端）"]);
    expect(form.get("[data-testid=external-customs]").findAll("option").map((o) => o.text())).toEqual(["（不填）", "非經海關出口（後端）", "經海關出口（後端）"]);
    await form.get("[data-testid=external-customs]").setValue("2");
    await form.get("[data-testid=external-zero-reason]").setValue("71");
    // 金額只收整數元
    await form.get("[data-testid=external-net]").setValue("12.5");
    await form.trigger("submit");
    await settle();
    expect(form.get("[data-testid=external-error]").text()).toBe("未稅金額請填 0 以上的整數元。");
    expect(callsTo(fetchMock, `${API}/external`)).toHaveLength(0);
    await form.get("[data-testid=external-net]").setValue("");
    await form.trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/external`)[0])).toEqual({
      invoice_no: "AB12345678",
      invoice_date: "2026-11-05",
      external_kind: "triplicate",
      tax_type: "zero_rated",
      total: 5000,
      customs_clearance_mark: "2",
      zero_tax_reason: "71",
    });
    expect(form.get("[data-testid=external-error]").text()).toBe("發票 AB12345678 已經登錄過了（後端）");
  });

  it("home card states", async () => {
    const summary = (over: Record<string, unknown>) => ({ status: "testing", status_label: "電子發票尚未開通（後端）", headline: "電子發票尚未開通（後端）", attention_count: 0, held_count: 0, current_period: "11512", current_period_label: "115年11-12月（後端）", ...over });
    stubApi(einvBase({ [`${API}/summary`]: summary({ held_count: 3 }) }));
    const first = await mountApp("/");
    expect(first.wrapper.get("[data-testid=home-einvoice-headline]").text()).toBe("電子發票尚未開通（後端）");
    // 連結不看狀態代碼：有設定權限就給設定精靈，沒有異常就不給「需要處理」
    expect(first.wrapper.get("[data-testid=home-einvoice-setup]").attributes("href")).toContain("/erp/einvoice/setup");
    expect(first.wrapper.find("[data-testid=home-einvoice-attention]").exists()).toBe(false);
    expect(first.wrapper.get("[data-testid=home-einvoice-meta]").text()).toBe("電子發票尚未開通（後端）・本期 115年11-12月（後端）");
    expect(first.wrapper.get("[data-testid=home-einvoice-held]").text()).toContain("3 張");
    first.wrapper.unmount();
    document.body.innerHTML = "";

    resetClient();
    stubApi(einvBase({ [`${API}/summary`]: summary({ status: "live", status_label: "啟用中（後端）", headline: "發票異常 2 張", attention_count: 2 }) }));
    const second = await mountApp("/");
    expect(second.wrapper.get("[data-testid=home-einvoice-headline]").text()).toBe("發票異常 2 張");
    expect(second.wrapper.get("[data-testid=home-einvoice-attention]").attributes("href")).toContain("/erp/einvoice/invoices?tab=attention");
    expect(second.wrapper.get("[data-testid=home-einvoice-setup]").attributes("href")).toContain("/erp/einvoice/setup");
    second.wrapper.unmount();
    document.body.innerHTML = "";

    // 暫停中：照登後端的標題
    resetClient();
    stubApi(einvBase({ [`${API}/summary`]: summary({ status: "suspended", status_label: "電子發票暫停中（後端）", headline: "電子發票暫停中（後端）" }) }));
    const third = await mountApp("/");
    expect(third.wrapper.get("[data-testid=home-einvoice-headline]").text()).toBe("電子發票暫停中（後端）");
  });

  it("home card without manage permission has no wizard link", async () => {
    stubApi(einvBase({ [`${API}/summary`]: { status: "not_configured", status_label: "電子發票尚未開通（後端）", headline: "電子發票尚未開通（後端）", attention_count: 1, held_count: 0, current_period: "11512", current_period_label: "115年11-12月" } }, EINV_PERMS.filter((p) => p !== "einvoice:manage")));
    const { wrapper } = await mountApp("/");
    expect(wrapper.get("[data-testid=home-einvoice-headline]").text()).toBe("電子發票尚未開通（後端）");
    expect(wrapper.find("[data-testid=home-einvoice-setup]").exists()).toBe(false);
    // 不替使用者猜角色（不寫「請老闆…」）
    expect(wrapper.get("[data-testid=home-einvoice]").text()).not.toContain("老闆");
    expect(wrapper.get("[data-testid=home-einvoice-attention]").attributes("href")).toContain("tab=attention");
  });
});
