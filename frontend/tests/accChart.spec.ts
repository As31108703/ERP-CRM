import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AccountOut } from "../src/api/types";
import AccountPicker from "../src/modules/accounting/production/components/AccountPicker.vue";
import { CHART_TTL_MS, invalidateChart, loadChart } from "../src/modules/accounting/production/components/useChart";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { ACC_MODULES, C1, roleView } from "./prodHarness";

beforeEach(() => {
  resetClient();
  invalidateChart();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const ACCOUNTS = "/api/v1/accounting/accounts";

function acc(code: string, name: string, over: Partial<AccountOut> = {}): AccountOut {
  return {
    id: `a-${code}`,
    code,
    name,
    parent_id: null,
    category: "asset",
    category_label: "資產（後端）",
    normal_side: "debit",
    postable: true,
    allows_children: true,
    system_roles: [],
    system_role: null,
    cost_class: null,
    requires_party: false,
    explanation: null,
    archived: false,
    template_code: code,
    balance: 0,
    row_version: 1,
    ...over,
  };
}

const OPTIONS = {
  item_types: [],
  account_roles: [
    { value: "ar", label: "應收帳款（後端）" },
    { value: "bank_fee", label: "銀行手續費（後端）" },
    { value: "platform_fee", label: "平台手續費（後端）" },
  ],
  vat_cycles: [
    { value: "bimonthly", label: "每兩個月（後端）" },
    { value: "monthly", label: "每個月（後端）" },
  ],
  vat_counties: [
    { value: "A", label: "臺北市（後端）" },
    { value: "F", label: "新北市（後端）" },
  ],
  vat_filer_modes: [
    { value: "1", label: "自行申報（後端）" },
    { value: "2", label: "委任申報（後端）" },
  ],
  normal_sides: [
    { value: "debit", label: "借方（後端）" },
    { value: "credit", label: "貸方（後端）" },
  ],
};

function base(role: Parameters<typeof roleView>[0] = "owner", over: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", ACC_MODULES),
    "/api/v1/erp/options": OPTIONS,
    ...over,
  };
}

const err = (status: number, code: string, message: string, detail?: Record<string, unknown>) => () =>
  json(status, { error: { code, message, ...(detail ? { detail } : {}) } });

describe("chart of accounts", () => {
  it("account picker shows explanation and hides parents", async () => {
    stubApi({
      [ACCOUNTS]: {
        items: [
          acc("1110", "現金及約當現金", { postable: false, explanation: "手上和銀行裡的錢" }),
          acc("1111", "庫存現金", { parent_id: "a-1110", explanation: "店裡收銀機和保險箱的現金" }),
          acc("1191", "應收帳款", { system_roles: ["ar"], system_role: "ar", requires_party: true, explanation: "客戶買了東西、還沒付的錢" }),
          acc("1192", "舊科目", { archived: true }),
        ],
      },
    });
    const wrapper = mount(AccountPicker, { props: { modelValue: null } });
    await settle();
    expect(wrapper.find("[data-testid=account-picker-opt-1110]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=account-picker-opt-1192]").exists()).toBe(false);
    const row = wrapper.get("[data-testid=account-picker-opt-1191]");
    expect(row.text()).toContain("1191 應收帳款");
    expect(row.text()).toContain("客戶買了東西、還沒付的錢");
    // 搜尋比對代碼或名稱（全形數字也找得到）
    await wrapper.get("[data-testid=account-picker-q]").setValue("１１９");
    expect(wrapper.findAll("[role=option]")).toHaveLength(1);
    await wrapper.get("[data-testid=account-picker-q]").setValue("現金");
    expect(wrapper.find("[data-testid=account-picker-opt-1111]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=account-picker-opt-1191]").exists()).toBe(false);
    await wrapper.get("[data-testid=account-picker-opt-1111]").trigger("click");
    expect(wrapper.emitted("update:modelValue")?.[0]).toEqual(["a-1111"]);
    // filter 再縮小範圍
    const only = mount(AccountPicker, { props: { modelValue: null, filter: (a: AccountOut) => a.requires_party, testid: "ar-picker" } });
    await settle();
    expect(only.findAll("[role=option]")).toHaveLength(1);
  });

  it("chart cache expires so other users' new accounts show up", async () => {
    const fetchMock = stubApi({ [ACCOUNTS]: { items: [acc("1191", "應收帳款")] } });
    vi.spyOn(Date, "now").mockReturnValue(1_000_000);
    await loadChart();
    await loadChart();
    expect(callsTo(fetchMock, ACCOUNTS, "GET")).toHaveLength(1);
    vi.spyOn(Date, "now").mockReturnValue(1_000_000 + CHART_TTL_MS + 1);
    await loadChart();
    expect(callsTo(fetchMock, ACCOUNTS, "GET")).toHaveLength(2);
    vi.restoreAllMocks();
  });

  it("move role and add child", async () => {
    const fee = { category: "non_operating", category_label: "營業外費損（後端）", normal_side: "debit" as const };
    let state: AccountOut[] = [
      acc("1191", "應收帳款", { system_roles: ["ar"], system_role: "ar", requires_party: true, explanation: "客戶買了東西、還沒付的錢" }),
      acc("7243", "手續費支出", { ...fee, system_roles: ["bank_fee", "platform_fee"], explanation: "付給銀行或平台的手續費" }),
    ];
    let childPosts = 0;
    const fetchMock = stubApi(
      base("owner", {
        [ACCOUNTS]: () => json(200, { items: state }),
        [`POST ${ACCOUNTS}`]: (_url: string, init: RequestInit) => {
          childPosts++;
          const body = JSON.parse(String(init.body)) as { parent_id: string; name: string };
          if (body.parent_id === "a-1191") {
            return json(409, { error: { code: "account_has_balance", message: "『1191 應收帳款』已經有傳票，不能再分細項；請改在同一層新增科目，或把角色移到新科目" } });
          }
          if (childPosts === 1) {
            state = [
              state[0],
              { ...state[1], postable: false, system_roles: [], system_role: null },
              acc("7243-01", body.name, { ...fee, id: "a-7243-01", parent_id: "a-7243", template_code: null, system_roles: ["bank_fee", "platform_fee"] }),
            ];
            return json(200, { result: "a-7243-01", moved_roles: ["bank_fee", "platform_fee"] });
          }
          state = [...state, acc("7243-02", body.name, { ...fee, id: "a-7243-02", parent_id: "a-7243", template_code: null })];
          return json(200, { result: "a-7243-02" });
        },
        [`POST ${ACCOUNTS}/roles/bank_fee/move`]: { result: null },
        // 可移動的目標由後端決定，前端照列（這裡刻意放一個不同類別的科目，證明前端不另外過濾）
        [`${ACCOUNTS}/role-targets?role=bank_fee`]: [
          { id: "a-7243-02", code: "7243-02", name: "平台手續費" },
          { id: "a-6124", code: "6124", name: "其他費用" },
        ],
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/accounts");
    expect(wrapper.get("[data-testid=acc-row-1191]").text()).toContain("客戶買了東西、還沒付的錢");
    // 角色名稱來自後端選項
    expect(wrapper.get("[data-testid=acc-row-7243]").text()).toContain("銀行手續費（後端）");

    // 在 7243 下新增細項：送出 POST /accounts，角色自動移到細項
    await wrapper.get("[data-testid=acc-add-child-7243]").trigger("click");
    await wrapper.get("[data-testid=acc-child-name]").setValue("銀行手續費");
    await wrapper.get("[data-testid=acc-child-form]").trigger("submit");
    await settle();
    const [first] = callsTo(fetchMock, ACCOUNTS);
    expect(bodyOf(first)).toEqual({ parent_id: "a-7243", name: "銀行手續費" });
    expect(wrapper.get("[data-testid=acc-notice]").text()).toContain("「銀行手續費（後端）」、「平台手續費（後端）」已移到新的細項");
    expect(wrapper.get("[data-testid=acc-row-7243]").text()).toContain("有細項，只用來加總");

    // 再新增 7243-02，把銀行手續費角色移過去
    await wrapper.get("[data-testid=acc-add-child-7243]").trigger("click");
    await wrapper.get("[data-testid=acc-child-name]").setValue("平台手續費");
    await wrapper.get("[data-testid=acc-child-form]").trigger("submit");
    await settle();
    await wrapper.get("[data-testid=acc-row-7243-01] [data-testid=acc-move-role-bank_fee]").trigger("click");
    await settle();
    // 下拉恰好是後端 role-targets 回傳的清單
    const targets = wrapper.findAll("[data-testid=acc-move-target] option").map((o) => o.text());
    expect(targets).toEqual(["（請選擇）", "7243-02 平台手續費", "6124 其他費用"]);
    await wrapper.get("[data-testid=acc-move-target]").setValue("a-7243-02");
    await wrapper.get("[data-testid=acc-move-form]").trigger("submit");
    await settle();
    const [move] = callsTo(fetchMock, `${ACCOUNTS}/roles/bank_fee/move`);
    expect(bodyOf(move)).toEqual({ to_account_id: "a-7243-02" });

    // 已有傳票的科目新增細項：顯示後端訊息原文
    await wrapper.get("[data-testid=acc-add-child-1191]").trigger("click");
    await wrapper.get("[data-testid=acc-child-name]").setValue("應收帳款－舊系統");
    await wrapper.get("[data-testid=acc-child-form]").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=acc-error-message]").text()).toBe("『1191 應收帳款』已經有傳票，不能再分細項；請改在同一層新增科目，或把角色移到新科目");
  });

  it("add child only where the backend allows it", async () => {
    stubApi(
      base("owner", {
        [ACCOUNTS]: {
          items: [
            acc("1113", "銀行存款", { postable: false, system_roles: ["bank"] }),
            acc("1113-01", "台北富邦活存", { parent_id: "a-1113", template_code: null, allows_children: false }),
          ],
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/accounts");
    // 銀行帳戶專用的科目不能分細項：後端給 allows_children=false，前端就不顯示按鈕
    expect(wrapper.find("[data-testid=acc-add-child-1113]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=acc-add-child-1113-01]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=acc-edit-1113-01]").exists()).toBe(true);
  });

  it("normal side editable only when the backend says so", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [ACCOUNTS]: {
          items: [
            acc("1111", "庫存現金"),
            acc("1185", "備抵損失—應收票據", { normal_side_editable: true, row_version: 2 }),
          ],
        },
        [`PATCH ${ACCOUNTS}/a-1185`]: { result: "a-1185" },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/accounts");
    await wrapper.get("[data-testid=acc-edit-1111]").trigger("click");
    expect(wrapper.find("[data-testid=acc-edit-normal-side]").exists()).toBe(false);
    await wrapper.get("[data-testid=acc-edit-1185]").trigger("click");
    const select = wrapper.get("[data-testid=acc-edit-normal-side]");
    // 選項名稱來自後端
    expect(select.findAll("option").map((o) => o.text())).toEqual(["借方（後端）", "貸方（後端）"]);
    await select.setValue("credit");
    await wrapper.get("[data-testid=acc-edit-form]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, `${ACCOUNTS}/a-1185`, "PATCH");
    expect(bodyOf(patch)).toEqual({ normal_side: "credit" });
    expect(header(patch, "If-Match-Record")).toBe("2");
  });

  it("archive sends row version and shows backend message", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [ACCOUNTS]: { items: [acc("1191", "應收帳款", { system_roles: ["ar"], row_version: 4 })] },
        [`POST ${ACCOUNTS}/a-1191/archive`]: err(409, "account_role_missing", "這個科目上還有「應收帳款」角色，請先把角色移到其他科目再封存。", {
          links: [{ label: "看科目表", to: "/erp/accounting/accounts" }],
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/accounts");
    await wrapper.get("[data-testid=acc-archive-1191]").trigger("click");
    await settle();
    // 先確認才送出
    expect(callsTo(fetchMock, `${ACCOUNTS}/a-1191/archive`)).toHaveLength(0);
    await wrapper.get("[data-testid=acc-archive-confirm-1191]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, `${ACCOUNTS}/a-1191/archive`);
    expect(header(call, "If-Match-Record")).toBe("4");
    expect(wrapper.get("[data-testid=acc-error-message]").text()).toBe("這個科目上還有「應收帳款」角色，請先把角色移到其他科目再封存。");
    expect(wrapper.find("[data-testid=acc-error-link]").attributes("href")).toContain("/erp/accounting/accounts");
  });

  it("read-only role sees no write buttons", async () => {
    // 會計設定權限以外的角色（這裡用一個只有 accounting:read 的檢視）不顯示任何寫入按鈕
    const view = { ...roleView("bookkeeper", C1, "csrf-view", ACC_MODULES), permissions: ["accounting:read", "company:read"] };
    stubApi(base("bookkeeper", { "/api/v1/workspace/view": view, [ACCOUNTS]: { items: [acc("1191", "應收帳款", { system_roles: ["ar"] })] } }));
    const { wrapper } = await mountApp("/erp/accounting/accounts");
    expect(wrapper.find("[data-testid=page-acc-accounts]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=acc-add-child-1191]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=acc-move-role-ar]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=acc-add-standard]").exists()).toBe(false);
  });

  it("add standard account", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [ACCOUNTS]: { items: [] },
        [`${ACCOUNTS}/standard`]: { items: [{ code: "1141", name: "短期投資", level: 4 }] },
        [`POST ${ACCOUNTS}`]: { result: "a-1141" },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/accounts");
    await wrapper.get("[data-testid=acc-add-standard]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=acc-standard-add-1141]").trigger("click");
    await settle();
    const [post] = callsTo(fetchMock, ACCOUNTS);
    expect(bodyOf(post)).toEqual({ template_code: "1141" });
  });

  it("bank account form normalizes and explains", async () => {
    const message = "這個帳號已經登記為「臺北富邦活存」，不用重複新增。";
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/accounting/bank-accounts": { items: [] },
        "POST /api/v1/accounting/bank-accounts": err(409, "bank_account_taken", message),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/bank-accounts");
    await wrapper.get("[data-testid=bank-create]").trigger("click");
    // 說明會自動建立同名科目，帳號可以照存摺寫法輸入
    expect(wrapper.get("[data-testid=bank-explain]").text()).toContain("自動建立");
    expect(wrapper.get("[data-testid=bank-account-hint]").text()).toContain("橫線和空白會自動去掉");
    // 格式規則交給後端：前端不限制長度
    for (const f of ["bank_code", "branch_code", "account_no"]) {
      expect(wrapper.get(`[data-testid=bank-field-${f}]`).attributes("maxlength")).toBeUndefined();
    }
    await wrapper.get("[data-testid=bank-field-display_name]").setValue("臺北富邦活存");
    await wrapper.get("[data-testid=bank-field-bank_code]").setValue("012");
    await wrapper.get("[data-testid=bank-field-account_no]").setValue("1234-5678-9012");
    await wrapper.get("[data-testid=bank-form]").trigger("submit");
    await settle();
    const [post] = callsTo(fetchMock, "/api/v1/accounting/bank-accounts");
    expect(bodyOf(post)).toEqual({ bank_code: "012", account_no: "1234-5678-9012", display_name: "臺北富邦活存" });
    // 後端訊息原文，不被前端的進銷存錯誤說明改寫
    expect(wrapper.get("[data-testid=bank-error-message]").text()).toBe(message);
  });

  it("bank account list shows normalized number", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/accounting/bank-accounts": {
          items: [{ id: "b1", bank_code: "012", branch_code: null, account_no: "123456789012", display_name: "臺北富邦活存", account_id: "a-1113-01", account_code: "1113-01", opening_date: null, archived_at: null, row_version: 1 }],
        },
        "POST /api/v1/accounting/bank-accounts/b1/archive": { result: "b1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/bank-accounts");
    const row = wrapper.get("[data-testid=bank-row-b1]").text();
    expect(row).toContain("123456789012");
    expect(row).toContain("1113-01");
    // 封存要先確認，取消就不送出
    await wrapper.get("[data-testid=bank-archive-b1]").trigger("click");
    expect(wrapper.find("[data-testid=bank-archive-confirm-b1]").exists()).toBe(true);
    expect(callsTo(fetchMock, "/api/v1/accounting/bank-accounts/b1/archive")).toHaveLength(0);
    // 按「取消」：確認按鈕收起來，也不送出
    await wrapper.get("[data-testid=bank-archive-cancel-b1]").trigger("click");
    expect(wrapper.find("[data-testid=bank-archive-confirm-b1]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=bank-archive-b1]").exists()).toBe(true);
    await settle();
    expect(callsTo(fetchMock, "/api/v1/accounting/bank-accounts/b1/archive")).toHaveLength(0);
    await wrapper.get("[data-testid=bank-archive-b1]").trigger("click");
    await wrapper.get("[data-testid=bank-archive-confirm-b1]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/accounting/bank-accounts/b1/archive");
    expect(header(call, "If-Match-Record")).toBe("1");
  });

  it("settings locks and saves with row version", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/accounting/settings": {
          coa_template: "tw-112",
          coa_template_label: "商業會計項目表 112 年版（後端）",
          fiscal_start_month: 1,
          vat_cycle: "bimonthly",
          require_review_before_close: false,
          opening_skipped: false,
          row_version: 3,
          fiscal_year_locked: true,
          vat_cycle_locked: false,
        },
        "PATCH /api/v1/accounting/settings": { result: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/settings");
    expect(wrapper.get("[data-testid=accset-coa]").text()).toBe("商業會計項目表 112 年版（後端）");
    expect((wrapper.get("[data-testid=accset-fiscal-start]").element as HTMLSelectElement).disabled).toBe(true);
    expect(wrapper.find("[data-testid=accset-fiscal-locked]").exists()).toBe(true);
    // 申報週期的名稱來自後端選項
    expect(wrapper.findAll("[data-testid=accset-vat-cycle] option").map((o) => o.text())).toEqual(["每兩個月（後端）", "每個月（後端）"]);
    await wrapper.get("[data-testid=accset-vat-cycle]").setValue("monthly");
    await wrapper.get("[data-testid=accset-review]").setValue(true);
    await wrapper.get("[data-testid=accset-form]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/accounting/settings", "PATCH");
    expect(bodyOf(patch)).toEqual({ vat_cycle: "monthly", require_review_before_close: true });
    expect(header(patch, "If-Match-Record")).toBe("3");
  });

  it("settings edits the VAT filer data and sends only changes", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/accounting/settings": {
          coa_template: "tw-112",
          fiscal_start_month: 1,
          vat_cycle: "bimonthly",
          require_review_before_close: false,
          opening_skipped: false,
          row_version: 4,
          fiscal_year_locked: false,
          vat_cycle_locked: false,
          vat_tax_registration_no: null,
          vat_county_code: null,
          vat_filer_mode: "1",
          vat_filer_mode_label: "自行申報（後端）",
          vat_filer_id: null,
          vat_filer_name: "王小明",
          vat_filer_phone_area: null,
          vat_filer_phone: null,
          vat_filer_phone_ext: null,
          vat_agent_registration_no: null,
        },
        "PATCH /api/v1/accounting/settings": { result: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/settings");
    // 縣市別與申報方式的選項來自後端
    expect(wrapper.findAll("[data-testid=accset-county] option").map((o) => o.text())).toEqual(["（還沒選）", "臺北市（後端）", "新北市（後端）"]);
    expect((wrapper.get("[data-testid=accset-filer-name]").element as HTMLInputElement).value).toBe("王小明");
    // 自行申報不用填代理申報人登錄字號；改成委任才出現
    expect(wrapper.find("[data-testid=accset-agent-no]").exists()).toBe(false);
    await wrapper.get("[data-testid=accset-tax-reg]").setValue(" 123456789 ");
    await wrapper.get("[data-testid=accset-county]").setValue("F");
    await wrapper.get("[data-testid=accset-filer-mode]").setValue("2");
    await wrapper.get("[data-testid=accset-agent-no]").setValue("(99)台財稅登字第 1 號");
    await wrapper.get("[data-testid=accset-filer-name]").setValue("");
    await wrapper.get("[data-testid=accset-form]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/accounting/settings", "PATCH");
    expect(bodyOf(patch)).toEqual({
      vat_tax_registration_no: "123456789",
      vat_county_code: "F",
      vat_filer_mode: "2",
      vat_filer_name: null,
      vat_agent_registration_no: "(99)台財稅登字第 1 號",
    });
    expect(header(patch, "If-Match-Record")).toBe("4");
  });

  it("settings read-only for roles without accounting:settings", async () => {
    const view = { ...roleView("bookkeeper", C1, "csrf-view", ACC_MODULES), permissions: ["accounting:read", "company:read"] };
    stubApi(
      base("bookkeeper", {
        "/api/v1/workspace/view": view,
        "/api/v1/accounting/settings": { coa_template: "tw-117", fiscal_start_month: 1, vat_cycle: "bimonthly", require_review_before_close: false, opening_skipped: true, row_version: 1, fiscal_year_locked: false, vat_cycle_locked: false },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/settings");
    expect(wrapper.find("[data-testid=accset-save]").exists()).toBe(false);
    expect((wrapper.get("[data-testid=accset-vat-cycle]").element as HTMLSelectElement).disabled).toBe(true);
    expect((wrapper.get("[data-testid=accset-tax-reg]").element as HTMLInputElement).disabled).toBe(true);
    expect(wrapper.find("[data-testid=accset-opening-skipped]").exists()).toBe(true);
    // 後端沒給名稱時不露出內部代碼
    expect(wrapper.get("[data-testid=accset-coa]").text()).not.toContain("tw-117");
  });
});
