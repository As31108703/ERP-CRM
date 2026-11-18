import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { einvBase } from "./einvoiceHarness";
import "../src/modules/einvoice/production/SetupWizard.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/einvoice";
type Obj = Record<string, unknown>;

const KEYS = ["seller", "apply_tracks", "contract", "credentials", "tracks", "trial", "live"];

function settings(over: Obj = {}, done: string[] = []): Obj {
  return {
    provider: "ecpay",
    status: "testing",
    seller_name: "好朋友商行",
    seller_address: "臺北市中正區",
    person_in_charge: "王小明",
    phone: "02-12345678",
    default_carrier_policy: "vendor",
    auto_issue: true,
    default_zero_tax_reason: null,
    default_customs_clearance_mark: null,
    wizard_acks: { apply_tracks: false, contract: false },
    merchant_id_test: "2000132",
    merchant_id_live: null,
    credentials: {
      test: { configured: true, last4: "4567", updated_at: "2026-11-05T10:00:00+08:00" },
      live: { configured: false, last4: null, updated_at: null },
    },
    test_ok_at: null,
    live_ok_at: null,
    activated_at: null,
    suspended_reason: null,
    trial: { b2c_issued: false, b2b_issued: false, b2c_voided: false, b2b_voided: false, all_voided: false, items: [] },
    steps: KEYS.map((key) => ({ key, done: done.includes(key) })),
    stub: false,
    row_version: 5,
    ...over,
  };
}

const typeInto = (el: Element | null, value: string) => {
  const input = el as HTMLInputElement;
  input.value = value;
  input.dispatchEvent(new Event("input"));
};

describe("einvoice setup wizard", () => {
  it("wizard steps and masked credentials", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: settings({}, ["seller"]),
        [`PUT ${API}/credentials/test`]: { result: "c1", credential: { configured: true, last4: "9999", updated_at: "2026-11-06T10:00:00+08:00" } },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    // 七步，每步都有為什麼與去哪裡做
    for (const key of KEYS) {
      const step = wrapper.get(`[data-testid=setup-step-${key}]`);
      expect(step.text()).toContain("為什麼：");
      expect(step.text()).toContain("去哪裡做：");
    }
    expect(wrapper.get("[data-testid=setup-step-state-seller]").text()).toBe("已完成");
    expect(wrapper.get("[data-testid=setup-step-state-credentials]").text()).toBe("未完成");
    expect(wrapper.get("[data-testid=setup-step-apply_tracks]").find("a[href^='https://www.einvoice.nat.gov.tw']").exists()).toBe(true);
    expect(wrapper.get("[data-testid=setup-step-contract]").find("a[href^='https://www.ecpay.com.tw']").exists()).toBe(true);

    // 金鑰只顯示末四碼，輸入欄是空的
    expect(wrapper.get("[data-testid=credential-test-status]").text()).toBe("已設定（末四碼 4567）");
    const key = wrapper.get("[data-testid=credential-test-key]").element as HTMLInputElement;
    const iv = wrapper.get("[data-testid=credential-test-iv]").element as HTMLInputElement;
    expect(key.value).toBe("");
    expect(iv.value).toBe("");
    expect(key.type).toBe("password");
    // 沒重新輸入金鑰不能送出
    const save = wrapper.get("[data-testid=credential-test-save]").element as HTMLButtonElement;
    expect(save.disabled).toBe(true);

    typeInto(key, "ejCk326UnaZWKisg");
    typeInto(iv, "q9jcZX8Ib9LM8wYk");
    await settle();
    expect(save.disabled).toBe(false);
    await wrapper.get("[data-testid=credential-test-save]").trigger("click");
    await settle();
    const calls = callsTo(fetchMock, `${API}/credentials/test`, "PUT");
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ merchant_id: "2000132", hash_key: "ejCk326UnaZWKisg", hash_iv: "q9jcZX8Ib9LM8wYk" });
    // 送出後輸入欄清空，金鑰不留在畫面、也不存成未確認的操作
    expect(key.value).toBe("");
    expect(iv.value).toBe("");
    expect(document.body.innerHTML).not.toContain("ejCk326UnaZWKisg");
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain("ejCk326UnaZWKisg");
  });

  it("connection test error shown verbatim", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: settings(),
        [`POST ${API}/settings/test-connection`]: err(502, "provider_error", "綠界回覆：特店編號或金鑰不正確（後端）"),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    await wrapper.get("[data-testid=credential-test-test]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/settings/test-connection`)[0])).toEqual({ environment: "test" });
    expect(wrapper.get("[data-testid=credential-test-error]").text()).toBe("綠界回覆：特店編號或金鑰不正確（後端）");
  });

  it("trial success explains not taxed", async () => {
    let issued = false;
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: () =>
          new Response(
            JSON.stringify(
              settings({
                trial: {
                  b2c_issued: issued,
                  b2b_issued: false,
                  all_voided: false,
                  items: issued ? [{ id: "t1", kind: "b2c", number: "ZZ00000001", issued_at: "2026-11-06T10:00:00+08:00", status: "issued" }] : [],
                },
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        [`POST ${API}/trials`]: () => {
          issued = true;
          return new Response(JSON.stringify({ result: "t1" }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
        [`POST ${API}/trials/t1/void`]: { result: "t1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    await wrapper.get("[data-testid=setup-trial-b2c]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/trials`)[0])).toEqual({ kind: "b2c" });
    expect(wrapper.get("[data-testid=setup-notice-trial]").text()).toContain("這張是測試發票，不會列入營業稅");
    const item = wrapper.get("[data-testid=setup-trial-t1]");
    expect(item.text()).toContain("ZZ00000001");
    expect(item.text()).toContain("不列入營業稅");
    await wrapper.get("[data-testid=setup-trial-void-t1]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/trials/t1/void`)[0])).toEqual({});
  });

  it("activation missing steps listed", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: settings({}, ["seller", "apply_tracks", "contract", "credentials", "tracks", "trial"]),
        [`POST ${API}/settings/activate`]: err(409, "einvoice_not_ready", "還有步驟沒有完成，完成後才能啟用電子發票。（後端）", { missing: ["trial"] }),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    expect(wrapper.get("[data-testid=setup-step-state-trial]").text()).toBe("已完成");
    const activate = wrapper.get("[data-testid=setup-activate]").element as HTMLButtonElement;
    // 沒勾確認不能啟用
    expect(activate.disabled).toBe(true);
    await wrapper.get("[data-testid=setup-confirm]").setValue(true);
    await wrapper.get("[data-testid=setup-step-live] form.einv-step__form").trigger("submit");
    await settle();
    const calls = callsTo(fetchMock, `${API}/settings/activate`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ confirm: true });
    expect(wrapper.get("[data-testid=setup-step-state-trial]").text()).toBe("未完成");
    expect(wrapper.get("[data-testid=setup-missing]").text()).toBe("還沒完成：試開一張");
    expect(wrapper.get("[data-testid=setup-error-live]").text()).toBe("還有步驟沒有完成，完成後才能啟用電子發票。（後端）");
  });

  it("seller save sends row version", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: settings({ seller_name: null }),
        [`PATCH ${API}/settings`]: { result: "c1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    await wrapper.get("[data-testid=setup-seller-name]").setValue("  好朋友商行有限公司 ");
    await wrapper.get("[data-testid=setup-step-seller] form").trigger("submit");
    await settle();
    const calls = callsTo(fetchMock, `${API}/settings`, "PATCH");
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ seller_name: "好朋友商行有限公司", seller_address: "臺北市中正區", person_in_charge: "王小明", phone: "02-12345678" });
    expect(header(calls[0], "If-Match-Record")).toBe("5");
    // 精靈勾選
    await wrapper.get("[data-testid=setup-ack-contract]").setValue(true);
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/settings`, "PATCH")[1])).toEqual({ wizard_acks: { contract: true } });
  });

  it("backlog select and release", async () => {
    const backlog = {
      pending_requests: [
        { request_id: 11, kind: "sale", source_doc_no: "SH-202611-0001", total: 1050, occurred_at: "2026-11-01T10:00:00+08:00" },
        { request_id: 12, kind: "sale", source_doc_no: "SH-202611-0002", total: 525, occurred_at: "2026-11-02T10:00:00+08:00" },
      ],
      held_invoices: [
        { invoice_id: "i-1", source_doc_no: "SH-202611-0003", total_amount: 2100, held_reason: "not_live" },
        { invoice_id: "i-2", source_doc_no: "SH-202611-0004", total_amount: 300, held_reason: "not_live" },
      ],
      pending_requests_next_cursor: null,
      held_invoices_next_cursor: null,
      store_sales: [{ store_sale_id: "ss1", doc_no: "POS-202611-0001", business_date: "2026-11-01", invoice_count: 3 }],
    };
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: settings({ status: "live", activated_at: "2026-11-06T10:00:00+08:00" }, KEYS),
        [`${API}/backlog`]: backlog,
        [`POST ${API}/backlog/release`]: { result: "2" },
        [`POST ${API}/backlog/store-sales`]: { result: "1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    const panel = wrapper.get("[data-testid=backlog-panel]");
    expect(panel.text()).toContain("SH-202611-0001");
    expect(panel.text()).toContain("1,050 元");
    const release = wrapper.get("[data-testid=backlog-release]").element as HTMLButtonElement;
    expect(release.disabled).toBe(true);
    await wrapper.get("[data-testid=backlog-request-12]").setValue(true);
    await wrapper.get("[data-testid=backlog-invoice-i-1]").setValue(true);
    await settle();
    expect(release.disabled).toBe(false);
    await wrapper.get("[data-testid=backlog-release]").trigger("click");
    await settle();
    const calls = callsTo(fetchMock, `${API}/backlog/release`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ request_ids: [12], invoice_ids: ["i-1"] });

    // 全選：兩份清單各自全選
    await wrapper.get("[data-testid=backlog-requests-all]").setValue(true);
    await wrapper.get("[data-testid=backlog-invoices-all]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=backlog-release]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/backlog/release`)[1])).toEqual({ request_ids: [11, 12], invoice_ids: ["i-1", "i-2"] });

    // 門市銷售單另外補登
    await wrapper.get("[data-testid=backlog-sale-ss1]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=backlog-register-sales]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/backlog/store-sales`)[0])).toEqual({ store_sale_ids: ["ss1"] });
  });

  it("backlog hidden before live and when empty", async () => {
    const empty = { pending_requests: [], held_invoices: [], pending_requests_next_cursor: null, held_invoices_next_cursor: null, store_sales: [] };
    const fetchMock = stubApi(einvBase({ [`${API}/settings`]: settings(), [`${API}/backlog`]: empty }));
    const { wrapper, router } = await mountApp("/erp/einvoice/setup");
    expect(wrapper.find("[data-testid=backlog-panel]").exists()).toBe(false);
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/backlog`)).toBe(false);
    stubApi(einvBase({ [`${API}/settings`]: settings({ status: "live" }, KEYS), [`${API}/backlog`]: empty }));
    await router.push("/erp/einvoice/invoices");
    await router.push("/erp/einvoice/setup");
    await settle();
    expect(wrapper.find("[data-testid=setup-live]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=backlog-panel]").exists()).toBe(false);
  });

  it("stub banner", async () => {
    stubApi(einvBase({ [`${API}/settings`]: settings({ stub: true }) }));
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    expect(wrapper.get("[data-testid=setup-stub]").text()).toContain("目前連的是綠界測試替身");
  });

  it("no stub banner against the real provider", async () => {
    stubApi(einvBase({ [`${API}/settings`]: settings({ stub: false }) }));
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    expect(wrapper.find("[data-testid=setup-stub]").exists()).toBe(false);
  });
});
