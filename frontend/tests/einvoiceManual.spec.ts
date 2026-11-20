import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi, waitFor } from "./authHarness";
import { json } from "./overviewHarness";
import { hold } from "./quiet";
import { err } from "./erpDocHarness";
import { einvBase, EINV_PERMS } from "./einvoiceHarness";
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
        [`POST ${API}/invoices`]: { result: "inv9" },
        [`${API}/invoices/inv9`]: () => undefined,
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

    // 載具類別的選項與名稱來自後端（/erp/options 的 einvoice_carrier_types）
    const type = wrapper.get("[data-testid=einv-consumer-carrier-type]");
    expect(type.findAll("option").map((o) => o.text())).toEqual(["（不用載具）", "手機條碼（後端）", "自然人憑證（後端）", "會員載具（後端）"]);
    await type.setValue("3J0002");
    await settle();

    await wrapper.get("[data-testid=einv-consumer-barcode]").setValue("/AB12");
    await settle();
    // 格式照後端選項的 pattern 檢查
    expect(wrapper.get("[data-testid=einv-consumer-barcode-check]").text()).toBe("手機條碼（後端）的號碼格式不正確，請再確認一次。");
    expect(callsTo(fetchMock, `${API}/verify`)).toHaveLength(0);

    await wrapper.get("[data-testid=einv-consumer-barcode]").setValue("/ABC1234");
    await waitFor(() => callsTo(fetchMock, `${API}/verify`).length > 0);
    const calls = callsTo(fetchMock, `${API}/verify`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ kind: "mobile_barcode", code: "/ABC1234" });
    expect(wrapper.get("[data-testid=einv-consumer-barcode-check]").text()).toBe("加值中心查不到這個手機條碼，請確認後再輸入（後端）");

    // 捐贈碼同樣先檢查格式
    await wrapper.get("[data-testid=einv-consumer-love]").setValue("12");
    await settle();
    expect(wrapper.get("[data-testid=einv-consumer-love-check]").text()).toBe("捐贈碼是 3 到 7 位數字");
    expect(callsTo(fetchMock, `${API}/verify`)).toHaveLength(1);
    await wrapper.get("[data-testid=einv-consumer-love]").setValue("");
    await settle();

    // 送出時帶使用者選的載具類別
    await wrapper.get("[data-testid=einv-line-desc-0]").setValue("維修");
    await wrapper.get("[data-testid=einv-line-price-0]").setValue("500");
    await wrapper.get("[data-testid=einv-issue-form]").trigger("submit");
    await settle();
    const issued = callsTo(fetchMock, `${API}/invoices`);
    expect(issued).toHaveLength(1);
    expect(bodyOf(issued[0])).toMatchObject({ carrier_type: "3J0002", carrier_id: "/ABC1234" });
  });

  it("love code verify waits for typing to stop", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`POST ${API}/verify`]: (_url: string, init: RequestInit) => json(200, { valid: true, message: null, echo: init.body }),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    await wrapper.get("[data-testid=einv-buyer-b2c]").setValue(true);
    await settle();
    (wrapper.get("[data-testid=einv-consumer]").element as HTMLDetailsElement).open = true;
    const love = wrapper.get("[data-testid=einv-consumer-love]");
    // 一個字一個字打：3 到 7 碼都是合法長度，但只在停下來後問一次
    for (const code of ["123", "1234", "12345", "123456", "1234567"]) await love.setValue(code);
    await waitFor(() => callsTo(fetchMock, `${API}/verify`).length > 0);
    const calls = callsTo(fetchMock, `${API}/verify`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ kind: "love_code", code: "1234567" });
    expect(wrapper.get("[data-testid=einv-consumer-love-check]").text()).toBe("加值中心確認有這個捐贈碼。");
  });

  it("pending verify is cancelled when input turns invalid or the type is cleared", async () => {
    const fetchMock = stubApi(einvBase({ [`POST ${API}/verify`]: { valid: true, message: null } }));
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    await wrapper.get("[data-testid=einv-buyer-b2c]").setValue(true);
    await settle();
    (wrapper.get("[data-testid=einv-consumer]").element as HTMLDetailsElement).open = true;
    // 每一半的結束點都用「另一欄」的合法輸入：同一欄再輸入本來就會清掉該欄先前的計時器，
    // 驗不到「改成不合法或清空時取消」（T14 re-review N-2）。計時器依排定先後觸發，結束點送出時，
    // 前面沒取消的計時器一定已經送出了。
    const verified = () => callsTo(fetchMock, `${API}/verify`).map((c) => (bodyOf(c) as { code: string }).code);
    // 捐贈碼：合法後馬上改成不合法；結束點是手機條碼
    const love = wrapper.get("[data-testid=einv-consumer-love]");
    await love.setValue("1234567");
    await love.setValue("12");
    await wrapper.get("[data-testid=einv-consumer-carrier-type]").setValue("3J0002");
    await settle();
    await wrapper.get("[data-testid=einv-consumer-barcode]").setValue("/XYZ9876");
    await waitFor(() => verified().length > 0);
    expect(verified()).toEqual(["/XYZ9876"]);
    // 手機條碼：合法後馬上把類別改回「不用載具」；結束點是捐贈碼
    await wrapper.get("[data-testid=einv-consumer-barcode]").setValue("/ABC1234");
    await wrapper.get("[data-testid=einv-consumer-carrier-type]").setValue("");
    await love.setValue("7654321");
    await waitFor(() => verified().length > 1);
    expect(verified()).toEqual(["/XYZ9876", "7654321"]);
  });

  it("citizen certificate uses backend pattern and is not verified", async () => {
    const fetchMock = stubApi(einvBase({ [`POST ${API}/verify`]: { valid: true, message: null } }));
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    await wrapper.get("[data-testid=einv-buyer-b2c]").setValue(true);
    await settle();
    (wrapper.get("[data-testid=einv-consumer]").element as HTMLDetailsElement).open = true;
    await wrapper.get("[data-testid=einv-consumer-carrier-type]").setValue("CQ0001");
    await settle();
    await wrapper.get("[data-testid=einv-consumer-barcode]").setValue("/ABC1234");
    await settle();
    expect(wrapper.get("[data-testid=einv-consumer-barcode-check]").text()).toBe("自然人憑證（後端）的號碼格式不正確，請再確認一次。");
    await wrapper.get("[data-testid=einv-consumer-barcode]").setValue("AB12345678901234");
    await settle();
    expect(wrapper.find("[data-testid=einv-consumer-barcode-check]").exists()).toBe(false);
    expect(callsTo(fetchMock, `${API}/verify`)).toHaveLength(0);
  });

  it("member carrier has no number field and the page reads options once", async () => {
    const fetchMock = stubApi(einvBase({ [`POST ${API}/invoices`]: { result: "inv9" }, [`${API}/invoices/inv9`]: () => undefined }));
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    await wrapper.get("[data-testid=einv-buyer-b2c]").setValue(true);
    await settle();
    // 消費者選項用頁面讀的那一次選項，不自己再讀
    expect(fetchMock.mock.calls.filter((c) => c[0] === "/api/v1/erp/options")).toHaveLength(1);
    (wrapper.get("[data-testid=einv-consumer]").element as HTMLDetailsElement).open = true;
    // 先選手機條碼並打號碼，再改成會員載具：後端沒給格式也不驗證，就沒有號碼欄，也不送之前打的號碼
    await wrapper.get("[data-testid=einv-consumer-carrier-type]").setValue("3J0002");
    await settle();
    await wrapper.get("[data-testid=einv-consumer-barcode]").setValue("/ABC1234");
    await settle();
    await wrapper.get("[data-testid=einv-consumer-carrier-type]").setValue("vendor");
    await settle();
    expect(wrapper.find("[data-testid=einv-consumer-barcode]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=einv-consumer-barcode-check]").exists()).toBe(false);
    await wrapper.get("[data-testid=einv-line-desc-0]").setValue("顧問費");
    await wrapper.get("[data-testid=einv-line-price-0]").setValue("1050");
    await wrapper.get("[data-testid=einv-issue-form]").trigger("submit");
    await settle();
    const issued = callsTo(fetchMock, `${API}/invoices`);
    expect(issued).toHaveLength(1);
    expect(bodyOf(issued[0]).carrier_type).toBe("vendor");
    expect(bodyOf(issued[0])).not.toHaveProperty("carrier_id");
  });

  it("slow old verify answer does not replace the newer one", async () => {
    let releaseOld = () => {};
    const gate = hold(new Promise<void>((r) => (releaseOld = r)));
    const fetchMock = stubApi(
      einvBase({
        [`POST ${API}/verify`]: async (_url: string, init: RequestInit) => {
          const code = (JSON.parse(String(init.body)) as { code: string }).code;
          if (code === "/AAA1111") {
            await gate;
            return json(200, { valid: false, message: "舊的回答（後端）" });
          }
          return json(200, { valid: true, message: null });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    await wrapper.get("[data-testid=einv-buyer-b2c]").setValue(true);
    await settle();
    (wrapper.get("[data-testid=einv-consumer]").element as HTMLDetailsElement).open = true;
    await wrapper.get("[data-testid=einv-consumer-carrier-type]").setValue("3J0002");
    await settle();
    const barcode = wrapper.get("[data-testid=einv-consumer-barcode]");
    await barcode.setValue("/AAA1111");
    await waitFor(() => callsTo(fetchMock, `${API}/verify`).length === 1);
    await barcode.setValue("/BBB2222");
    await waitFor(() => callsTo(fetchMock, `${API}/verify`).length === 2);
    expect(wrapper.get("[data-testid=einv-consumer-barcode-check]").text()).toBe("加值中心確認有這個載具號碼。");
    releaseOld();
    await settle();
    expect(wrapper.get("[data-testid=einv-consumer-barcode-check]").text()).toBe("加值中心確認有這個載具號碼。");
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

  it("not live without manage permission has no setup link", async () => {
    stubApi(
      einvBase(
        { [`POST ${API}/invoices`]: err(409, "einvoice_not_live", "電子發票還沒啟用，請先完成『電子發票設定』（後端）") },
        EINV_PERMS.filter((p) => p !== "einvoice:manage"),
      ),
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
    // 沒有設定權限：不給會被路由擋回來的連結
    expect(box.find("[data-testid=einv-setup-link]").exists()).toBe(false);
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

describe("einvoice manual issue notes", () => {
  it("shows the backend notes about posting and the opening date verbatim", async () => {
    stubApi(einvBase({ [`${API}/manual-notes`]: { notes: ["會自動記銷貨收入與銷項稅額（後端）", "開帳日會鎖住（後端）"] } }));
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    await settle();
    const notes = wrapper.get("[data-testid=einv-manual-notes]").findAll("p").map((p) => p.text());
    expect(notes).toEqual(["會自動記銷貨收入與銷項稅額（後端）", "開帳日會鎖住（後端）"]);
  });

  it("no notes block when the backend has none", async () => {
    stubApi(einvBase({ [`${API}/manual-notes`]: { notes: [] } }));
    const { wrapper } = await mountApp("/erp/einvoice/issue");
    await settle();
    expect(wrapper.find("[data-testid=einv-manual-notes]").exists()).toBe(false);
  });
});
