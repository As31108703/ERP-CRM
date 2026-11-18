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
const LABELS: Record<string, string> = {
  seller: "確認賣方資料（後端）",
  apply_tracks: "申請電子發票字軌（後端）",
  contract: "與綠界簽約（後端）",
  credentials: "填入測試金鑰（後端）",
  tracks: "設定字軌（後端）",
  trial: "試開一張（後端）",
  live: "切換為正式（後端）",
};
const LIVE_KEYS = { key: "live_credentials", step: "live", label: "正式環境的特店編號與金鑰，並完成正式環境連線測試（後端）" };
const TRIAL_MISSING = { key: "trial", step: "trial", label: "B2C 與 B2B 各試開一張並作廢（後端）" };

function settings(over: Obj = {}, done: string[] = []): Obj {
  return {
    provider: "ecpay",
    status: "testing",
    status_label: "設定中（後端）",
    actions: { activate: true, suspend: false, resume: false },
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
    steps: KEYS.map((key) => ({ key, label: LABELS[key], done: done.includes(key) })),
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
                  items: issued ? [{ id: "t1", kind: "b2c", number: "ZZ00000001", issued_at: "2026-11-06T10:00:00+08:00", status: "issued", status_label: "已開立（後端）", actions: { void: true } }] : [],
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
        [`POST ${API}/settings/activate`]: err(409, "einvoice_not_ready", "還有步驟沒有完成，完成後才能啟用電子發票。（後端）", { missing: [TRIAL_MISSING] }),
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
    expect(wrapper.get("[data-testid=setup-missing]").text()).toBe("還沒完成：B2C 與 B2B 各試開一張並作廢（後端）");
    expect(wrapper.get("[data-testid=setup-missing-trial]").text()).toBe("還沒完成：B2C 與 B2B 各試開一張並作廢（後端）");
    // 步驟名稱照後端
    expect(wrapper.get("[data-testid=setup-step-trial]").text()).toContain("試開一張（後端）");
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
        { request_id: 11, kind: "sale", kind_label: "出貨（後端）", source_doc_no: "SH-202611-0001", total: 1050, occurred_at: "2026-11-01T10:00:00+08:00" },
        { request_id: 12, kind: "sale", kind_label: "出貨（後端）", source_doc_no: "SH-202611-0002", total: 525, occurred_at: "2026-11-02T10:00:00+08:00" },
      ],
      held_invoices: [
        { invoice_id: "i-1", source_doc_no: "SH-202611-0003", total_amount: 2100, held_reason: "not_live", held_reason_label: "電子發票還沒啟用（後端）", kind_label: "出貨（後端）" },
        { invoice_id: "i-2", source_doc_no: "SH-202611-0004", total_amount: 300, held_reason: "not_live", held_reason_label: "電子發票還沒啟用（後端）", kind_label: "出貨（後端）" },
      ],
      pending_requests_next_cursor: null,
      held_invoices_next_cursor: null,
      store_sales: [{ store_sale_id: "ss1", doc_no: "POS-202611-0001", business_date: "2026-11-01", invoice_count: 3 }],
      actions: { send_held: true, register_store_sales: true },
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
    expect(panel.text()).toContain("電子發票還沒啟用（後端）");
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

  it("backlog follows backend actions and hides when empty", async () => {
    const empty = { pending_requests: [], held_invoices: [], pending_requests_next_cursor: null, held_invoices_next_cursor: null, store_sales: [], actions: { send_held: false, register_store_sales: false } };
    const held = { ...empty, held_invoices: [{ invoice_id: "i-1", source_doc_no: "SH-1", total_amount: 100, held_reason: "not_live", held_reason_label: "電子發票還沒啟用（後端）", kind_label: "出貨（後端）" }] };
    stubApi(einvBase({ [`${API}/settings`]: settings(), [`${API}/backlog`]: held }));
    const { wrapper, router } = await mountApp("/erp/einvoice/setup");
    // 還不能送出：照後端的 actions，不顯示送出鈕
    expect(wrapper.find("[data-testid=backlog-release]").exists()).toBe(false);
    // 後端沒給原因：只說目前不能送出，不猜是權限還是還沒啟用
    expect(wrapper.get("[data-testid=backlog-cannot-send]").text()).toBe("目前不能送出。");
    stubApi(einvBase({ [`${API}/settings`]: settings({ status: "live", actions: { activate: false, suspend: true, resume: false } }, KEYS), [`${API}/backlog`]: empty }));
    await router.push("/erp/einvoice/invoices");
    await router.push("/erp/einvoice/setup");
    await settle();
    expect(wrapper.find("[data-testid=backlog-panel]").exists()).toBe(false);
  });

  it("backlog load more merges both lists and sends only cursors that have a next page", async () => {
    const first = {
      pending_requests: [{ request_id: 1, kind: "sale", kind_label: "出貨（後端）", source_doc_no: "SH-1", total: 100, occurred_at: null }],
      held_invoices: [{ invoice_id: "i-1", source_doc_no: "SH-2", total_amount: 200, held_reason: "paused", held_reason_label: "關閉自動開立（後端）", kind_label: "出貨（後端）" }],
      pending_requests_next_cursor: "1",
      held_invoices_next_cursor: null,
      store_sales: [],
      actions: { send_held: true, register_store_sales: true },
    };
    const second = { ...first, pending_requests: [{ request_id: 2, kind: "sale", kind_label: "出貨（後端）", source_doc_no: "SH-3", total: 300, occurred_at: null }], held_invoices: [{ invoice_id: "i-9", source_doc_no: "不該出現", total_amount: 1, held_reason: "paused", held_reason_label: "x", kind_label: "x" }], pending_requests_next_cursor: null };
    const fetchMock = stubApi(einvBase({ [`${API}/settings`]: settings({ status: "live" }, KEYS), [`${API}/backlog`]: first, [`${API}/backlog?requests_cursor=1`]: second }));
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    await wrapper.get("[data-testid=backlog-more]").trigger("click");
    await settle();
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/backlog?requests_cursor=1`)).toBe(true);
    const panel = wrapper.get("[data-testid=backlog-panel]");
    expect(panel.text()).toContain("SH-1");
    expect(panel.text()).toContain("SH-3");
    expect(panel.text()).toContain("SH-2");
    expect(panel.text()).not.toContain("不該出現");
    expect(wrapper.find("[data-testid=backlog-more]").exists()).toBe(false);
  });

  it("missing live credentials marks the live step and clears after reload", async () => {
    let version = 5;
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: () => new Response(JSON.stringify(settings({ row_version: version }, ["seller", "apply_tracks", "contract", "credentials", "tracks", "trial"])), { status: 200, headers: { "Content-Type": "application/json" } }),
        [`POST ${API}/settings/activate`]: err(409, "einvoice_not_ready", "還有步驟沒有完成（後端）", { missing: [LIVE_KEYS] }),
        [`PATCH ${API}/settings`]: () => {
          version += 1;
          return new Response(JSON.stringify({ result: "c1" }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    await wrapper.get("[data-testid=setup-confirm]").setValue(true);
    await wrapper.get("[data-testid=setup-step-live] form.einv-step__form").trigger("submit");
    await settle();
    // 正式金鑰缺少：標在第 7 步，測試金鑰那一步照樣是已完成
    expect(wrapper.get("[data-testid=setup-step-state-live]").text()).toBe("未完成");
    expect(wrapper.get("[data-testid=setup-step-state-credentials]").text()).toBe("已完成");
    expect(wrapper.get("[data-testid=setup-missing-live]").text()).toContain("正式環境的特店編號與金鑰");
    expect(wrapper.find("[data-testid=setup-missing-credentials]").exists()).toBe(false);
    // 之後任何一次重新讀取設定，就以後端最新的步驟為準
    await wrapper.get("[data-testid=setup-step-seller] form").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, `${API}/settings`, "PATCH")).toHaveLength(1);
    expect(wrapper.find("[data-testid=setup-missing]").exists()).toBe(false);
  });

  it("stale write reloads settings and checkbox goes back", async () => {
    let version = 5;
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: () => new Response(JSON.stringify(settings({ row_version: version })), { status: 200, headers: { "Content-Type": "application/json" } }),
        [`PATCH ${API}/settings`]: () => {
          version = 6;
          return new Response(JSON.stringify({ error: { code: "record_stale", message: "這筆資料剛被別人修改，請重新整理後再改（後端）" } }), { status: 409, headers: { "Content-Type": "application/json" } });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    const box = wrapper.get("[data-testid=setup-ack-contract]");
    await box.setValue(true);
    await settle();
    expect(wrapper.get("[data-testid=setup-error-contract]").text()).toBe("這筆資料剛被別人修改，請重新整理後再改（後端）");
    // 勾選改回後端的值，並重新讀到新的 row_version
    expect((box.element as HTMLInputElement).checked).toBe(false);
    const auto = wrapper.get("[data-testid=setup-auto-issue]");
    await auto.setValue(false);
    await settle();
    const patches = callsTo(fetchMock, `${API}/settings`, "PATCH");
    expect(patches).toHaveLength(2);
    expect(header(patches[1], "If-Match-Record")).toBe("6");
    expect((auto.element as HTMLInputElement).checked).toBe(true);
  });

  it("credential inputs are cleared even when saving fails", async () => {
    stubApi(
      einvBase({
        [`${API}/settings`]: settings(),
        [`PUT ${API}/credentials/live`]: err(422, "credential_invalid", "特店編號格式不符（後端）"),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    await wrapper.get("[data-testid=credential-live-merchant-input]").setValue("3002607");
    const key = wrapper.get("[data-testid=credential-live-key]").element as HTMLInputElement;
    const iv = wrapper.get("[data-testid=credential-live-iv]").element as HTMLInputElement;
    typeInto(key, "pwFHCqoQZGmho4w6");
    typeInto(iv, "EkRm7iFT261dpevs");
    await settle();
    await wrapper.get("[data-testid=credential-live-save]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=credential-live-error]").text()).toBe("特店編號格式不符（後端）");
    // 後端明確拒絕：結果是確定的，不另外請使用者重新輸入
    expect(wrapper.find("[data-testid=credential-live-retype]").exists()).toBe(false);
    expect(key.value).toBe("");
    expect(iv.value).toBe("");
    expect(document.body.innerHTML).not.toContain("pwFHCqoQZGmho4w6");
  });

  it("credential save with unknown outcome asks to enter the keys again", async () => {
    let offline = true;
    stubApi(
      einvBase({
        [`${API}/settings`]: settings(),
        [`PUT ${API}/credentials/live`]: () => {
          if (!offline) return new Response(JSON.stringify({ result: "c1" }), { status: 200, headers: { "Content-Type": "application/json" } });
          offline = false;
          throw new TypeError("Failed to fetch");
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    await wrapper.get("[data-testid=credential-live-merchant-input]").setValue("3002607");
    typeInto(wrapper.get("[data-testid=credential-live-key]").element, "pwFHCqoQZGmho4w6");
    typeInto(wrapper.get("[data-testid=credential-live-iv]").element, "EkRm7iFT261dpevs");
    await settle();
    await wrapper.get("[data-testid=credential-live-save]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=credential-live-error]").text()).toBe("無法連線到伺服器，請確認網路後再試。");
    expect(wrapper.get("[data-testid=credential-live-retype]").text()).toBe("金鑰沒有確定存好，請重新輸入 HashKey 與 HashIV 再儲存一次。");
    expect(document.body.innerHTML).not.toContain("pwFHCqoQZGmho4w6");
    // 重新輸入並存好之後清掉這句
    typeInto(wrapper.get("[data-testid=credential-live-key]").element, "pwFHCqoQZGmho4w6");
    typeInto(wrapper.get("[data-testid=credential-live-iv]").element, "EkRm7iFT261dpevs");
    await settle();
    await wrapper.get("[data-testid=credential-live-save]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=credential-live-retype]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=credential-live-error]").exists()).toBe(false);
  });

  it("other reloads keep unsaved seller and defaults edits", async () => {
    let version = 5;
    let stale = false;
    let saved: Obj = {};
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: () => new Response(JSON.stringify(settings({ row_version: version, ...saved })), { status: 200, headers: { "Content-Type": "application/json" } }),
        [`PATCH ${API}/settings`]: (_url: string, init: RequestInit) => {
          if (stale) {
            stale = false;
            version += 1;
            return new Response(JSON.stringify({ error: { code: "record_stale", message: "這筆資料剛被別人修改，請重新整理後再改（後端）" } }), { status: 409, headers: { "Content-Type": "application/json" } });
          }
          const body = JSON.parse(String(init.body)) as Obj;
          if ("seller_name" in body) saved = { ...saved, seller_name: `${String(body.seller_name)}（後端整理過）` };
          version += 1;
          return new Response(JSON.stringify({ result: "c1" }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
        [`POST ${API}/tracks/sync`]: { result: "ok" },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    const name = () => (wrapper.get("[data-testid=setup-seller-name]").element as HTMLInputElement).value;
    const carrier = () => (wrapper.get("[data-testid=setup-default-carrier]").element as HTMLSelectElement).value;
    await wrapper.get("[data-testid=setup-seller-name]").setValue("還沒儲存的名稱");
    await wrapper.get("[data-testid=setup-default-carrier]").setValue((wrapper.get("[data-testid=setup-default-carrier]").findAll("option").at(-1)?.element as HTMLOptionElement).value);
    const picked = carrier();
    // 勾選、同步字軌都會重新讀設定，但不蓋掉還沒儲存的輸入
    await wrapper.get("[data-testid=setup-ack-contract]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=setup-tracks-sync]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/settings`, "GET").length).toBeGreaterThanOrEqual(3);
    expect(name()).toBe("還沒儲存的名稱");
    expect(carrier()).toBe(picked);
    // 儲存失敗（409）也留著，再存一次用新的版本號
    stale = true;
    await wrapper.get("[data-testid=setup-step-seller] form").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=setup-error-seller]").text()).toBe("這筆資料剛被別人修改，請重新整理後再改（後端）");
    expect(name()).toBe("還沒儲存的名稱");
    await wrapper.get("[data-testid=setup-step-seller] form").trigger("submit");
    await settle();
    const patches = callsTo(fetchMock, `${API}/settings`, "PATCH");
    expect(header(patches[patches.length - 1], "If-Match-Record")).toBe(String(version - 1));
    // 自己儲存成功後才換成後端的值；預設值表單沒存，照樣留著
    expect(name()).toBe("還沒儲存的名稱（後端整理過）");
    expect(carrier()).toBe(picked);
  });

  it("suspend and resume follow backend actions", async () => {
    let status = "live";
    const fetchMock = stubApi(
      einvBase({
        [`${API}/settings`]: () =>
          new Response(
            JSON.stringify(
              settings(
                status === "live"
                  ? { status, status_label: "啟用中（後端）", actions: { activate: false, suspend: true, resume: false } }
                  : { status, status_label: "電子發票暫停中（後端）", suspended_reason: "金鑰外洩", actions: { activate: false, suspend: false, resume: true } },
                KEYS,
              ),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        [`${API}/backlog`]: { pending_requests: [], held_invoices: [], pending_requests_next_cursor: null, held_invoices_next_cursor: null, store_sales: [], actions: { send_held: false, register_store_sales: false } },
        [`POST ${API}/settings/suspend`]: () => {
          status = "suspended";
          return new Response(JSON.stringify({ result: "c1" }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
        [`POST ${API}/settings/resume`]: err(409, "einvoice_not_ready", "請先測試正式環境的連線再恢復（後端）", { missing: [LIVE_KEYS] }),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    expect(wrapper.get("[data-testid=setup-status]").text()).toContain("啟用中（後端）");
    expect(wrapper.find("[data-testid=setup-activate]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=setup-resume]").exists()).toBe(false);
    await wrapper.get("[data-testid=setup-suspend-reason]").setValue("金鑰外洩");
    await wrapper.get("[data-testid=setup-step-live] form.einv-step__form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/settings/suspend`)[0])).toEqual({ reason: "金鑰外洩" });
    expect(wrapper.get("[data-testid=setup-status]").text()).toContain("電子發票暫停中（後端）：金鑰外洩");
    expect(wrapper.find("[data-testid=setup-suspend]").exists()).toBe(false);
    await wrapper.get("[data-testid=setup-resume]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/settings/resume`)[0])).toEqual({});
    expect(wrapper.get("[data-testid=setup-error-live]").text()).toBe("請先測試正式環境的連線再恢復（後端）");
    expect(wrapper.get("[data-testid=setup-missing-live]").text()).toContain("正式環境的特店編號與金鑰");
  });

  it("defaults use backend options", async () => {
    const fetchMock = stubApi(einvBase({ [`${API}/settings`]: settings({ default_carrier_policy: "vendor_member_carrier" }), [`PATCH ${API}/settings`]: { result: "c1" } }));
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    const carrier = wrapper.get("[data-testid=setup-default-carrier]");
    expect(carrier.findAll("option").map((o) => o.text())).toEqual(["存入加值中心會員載具（後端）", "列印紙本證明聯（後端）"]);
    await carrier.setValue("print");
    await wrapper.get("[data-testid=setup-default-zero-reason]").setValue("71");
    await wrapper.get("[data-testid=setup-default-customs]").setValue("2");
    await wrapper.get("[data-testid=setup-defaults] form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/settings`, "PATCH")[0])).toEqual({ default_carrier_policy: "print", default_zero_tax_reason: "71", default_customs_clearance_mark: "2" });
  });

  it("trial void button follows backend actions", async () => {
    stubApi(
      einvBase({
        [`${API}/settings`]: settings({
          trial: {
            b2c_issued: true,
            b2b_issued: false,
            all_voided: false,
            items: [
              { id: "t1", kind: "b2c", number: "ZZ00000001", issued_at: null, status: "issued", status_label: "已開立（後端）", actions: { void: false } },
              { id: "t2", kind: "b2b", number: "ZZ00000002", issued_at: null, status: "voided", status_label: "已作廢（後端）", actions: { void: false } },
            ],
          },
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/setup");
    expect(wrapper.find("[data-testid=setup-trial-void-t1]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=setup-trial-t2]").text()).toContain("已作廢（後端）");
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
