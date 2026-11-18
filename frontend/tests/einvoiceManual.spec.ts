import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { einvBase } from "./einvoiceHarness";
import "../src/modules/einvoice/production/ManualIssuePage.vue";
import "../src/modules/einvoice/production/InvoiceDetailPage.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/einvoice";

describe("einvoice manual issue", () => {
  it("consumer options collapsed and barcode validated", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`POST ${API}/verify`]: { valid: false, message: "加值中心查不到這個手機條碼，請確認後再輸入（後端）" },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    // 只先問有沒有統編
    expect(wrapper.find("[data-testid=einv-consumer]").exists()).toBe(false);
    await wrapper.get("[data-testid=einv-buyer-b2c]").setValue(true);
    await settle();
    const options = wrapper.get("[data-testid=einv-consumer]");
    expect((options.element as HTMLDetailsElement).open).toBe(false);
    (options.element as HTMLDetailsElement).open = true;

    await wrapper.get("[data-testid=einv-consumer-barcode]").setValue("/AB12");
    await settle();
    expect(wrapper.get("[data-testid=einv-consumer-barcode-check]").text()).toBe("手機條碼是 8 碼、以 / 開頭");
    expect(callsTo(fetchMock, `${API}/verify`)).toHaveLength(0);

    await wrapper.get("[data-testid=einv-consumer-barcode]").setValue("/ABC1234");
    await settle();
    const calls = callsTo(fetchMock, `${API}/verify`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ kind: "mobile_barcode", code: "/ABC1234" });
    expect(wrapper.get("[data-testid=einv-consumer-barcode-check]").text()).toBe("加值中心查不到這個手機條碼，請確認後再輸入（後端）");

    // 捐贈碼同樣先檢查格式
    await wrapper.get("[data-testid=einv-consumer-love]").setValue("12");
    await settle();
    expect(wrapper.get("[data-testid=einv-consumer-love-check]").text()).toBe("捐贈碼是 3 到 7 位數字");
    expect(callsTo(fetchMock, `${API}/verify`)).toHaveLength(1);
  });

  it("manual issue sends cents and tax mode", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`POST ${API}/invoices`]: { result: "inv9" },
        [`${API}/invoices/inv9`]: () => undefined,
      }),
    );
    const { wrapper, router } = await mountApp("/erp/einvoice/issue");
    await wrapper.get("[data-testid=einv-buyer-b2b]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=einv-tax-id]").setValue("12345675");
    await wrapper.get("[data-testid=einv-buyer-name]").setValue("好朋友公司");
    await wrapper.get("[data-testid=einv-line-desc-0]").setValue("顧問費");
    await wrapper.get("[data-testid=einv-line-qty-0]").setValue("2");
    await wrapper.get("[data-testid=einv-line-price-0]").setValue("1050.5");
    // 有統編預設未稅；改成含稅
    expect((wrapper.get("[data-testid=einv-price-net]").element as HTMLInputElement).checked).toBe(true);
    await wrapper.get("[data-testid=einv-price-gross]").setValue(true);
    await wrapper.get("[data-testid=einv-issue-form]").trigger("submit");
    await settle();
    const calls = callsTo(fetchMock, `${API}/invoices`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({
      price_includes_tax: true,
      buyer_tax_id: "12345675",
      buyer_name: "好朋友公司",
      lines: [{ description: "顧問費", qty: "2", unit_price_minor: 105050, tax_type: "taxable" }],
    });
    expect(router.currentRoute.value.fullPath).toBe("/erp/einvoice/invoices/inv9");

    // 沒有統編、單價未稅
    await router.push("/erp/einvoice/issue");
    await settle();
    await wrapper.get("[data-testid=einv-buyer-b2c]").setValue(true);
    await settle();
    expect((wrapper.get("[data-testid=einv-price-gross]").element as HTMLInputElement).checked).toBe(true);
    await wrapper.get("[data-testid=einv-price-net]").setValue(true);
    await wrapper.get("[data-testid=einv-buyer-email]").setValue("a@example.com");
    await wrapper.get("[data-testid=einv-line-desc-0]").setValue("維修");
    await wrapper.get("[data-testid=einv-line-price-0]").setValue("500");
    await wrapper.get("[data-testid=einv-line-tax-0]").setValue("exempt");
    await wrapper.get("[data-testid=einv-issue-form]").trigger("submit");
    await settle();
    const second = callsTo(fetchMock, `${API}/invoices`);
    expect(second).toHaveLength(2);
    expect(bodyOf(second[1])).toEqual({
      price_includes_tax: false,
      buyer_email: "a@example.com",
      lines: [{ description: "維修", qty: "1", unit_price_minor: 50000, tax_type: "exempt" }],
    });
  });

  it("not live shows setup link", async () => {
    stubApi(
      einvBase({
        [`POST ${API}/invoices`]: err(409, "einvoice_not_live", "電子發票還沒啟用，請先完成『電子發票設定』（後端）"),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    await wrapper.get("[data-testid=einv-buyer-b2c]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=einv-buyer-email]").setValue("a@example.com");
    await wrapper.get("[data-testid=einv-line-desc-0]").setValue("維修");
    await wrapper.get("[data-testid=einv-line-price-0]").setValue("500");
    await wrapper.get("[data-testid=einv-issue-form]").trigger("submit");
    await settle();
    const box = wrapper.get("[data-testid=einv-issue-error]");
    expect(box.text()).toContain("電子發票還沒啟用，請先完成『電子發票設定』（後端）");
    const link = box.get("[data-testid=einv-setup-link]");
    expect(link.text()).toBe("電子發票設定");
    expect(link.attributes("href")).toContain("/erp/einvoice/setup");
  });

  it("validation errors from backend shown verbatim without setup link", async () => {
    stubApi(
      einvBase({
        [`POST ${API}/invoices`]: err(422, "delivery_missing", "這張發票沒有載具、捐贈碼，也沒有買方 Email 或地址（後端）"),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    await wrapper.get("[data-testid=einv-buyer-b2c]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=einv-line-desc-0]").setValue("維修");
    await wrapper.get("[data-testid=einv-line-price-0]").setValue("500");
    await wrapper.get("[data-testid=einv-issue-form]").trigger("submit");
    await settle();
    const box = wrapper.get("[data-testid=einv-issue-error]");
    expect(box.text()).toBe("這張發票沒有載具、捐贈碼，也沒有買方 Email 或地址（後端）");
    expect(box.find("[data-testid=einv-setup-link]").exists()).toBe(false);
  });
});
