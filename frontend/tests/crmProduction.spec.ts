import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { useWorkspaceStore } from "../src/stores/workspace";
import { savePending } from "../src/api/pending";
import { C1, customer, roleView } from "./prodHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const FIRST = "/api/v1/crm/records?collection=customers&limit=50";

function base(over: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView("owner"),
    ...over,
  };
}

describe("production crm", () => {
  it("loads more pages with the cursor", async () => {
    const fetchMock = stubApi(
      base({
        [FIRST]: { items: [customer("c1"), customer("c2")], next_cursor: "cur-2" },
        "/api/v1/crm/records?collection=customers&cursor=cur-2&limit=50": { items: [customer("c3")], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/m/crm");
    expect(wrapper.find("[data-testid=page-crm-production]").exists()).toBe(true);
    // 不是模擬模式的頁面
    expect(wrapper.find("[data-testid=page-crm]").exists()).toBe(false);
    expect(wrapper.findAll("[data-testid=crm-row]")).toHaveLength(2);
    expect(header(callsTo(fetchMock, FIRST, "GET")[0], "X-Company-Id")).toBeTruthy();
    await wrapper.get("[data-testid=crm-load-more]").trigger("click");
    await settle();
    expect(wrapper.findAll("[data-testid=crm-row]")).toHaveLength(3);
    expect(wrapper.text()).toContain("客戶c3");
    expect(wrapper.find("[data-testid=crm-load-more]").exists()).toBe(false);
  });

  it("shows who changed the record on record_stale, with a refresh link", async () => {
    let reloaded = 0;
    const fetchMock = stubApi(
      base({
        [FIRST]: () => {
          reloaded += 1;
          return json(200, { items: [customer("c1", { row_version: reloaded > 1 ? 2 : 1, phone: "02-1234" })], next_cursor: null });
        },
        "PATCH /api/v1/crm/customers/c1": () =>
          json(409, { error: { code: "record_stale", message: "這筆資料剛被別人修改，請重新整理後再改", detail: { current_version: 2 } } }),
        "/api/v1/company/audit?limit=50": {
          items: [
            {
              at: "2026-11-03T01:00:00Z",
              actor: { id: "a2", display_name: "陳美玲" },
              firm: null,
              event: "customer.update",
              event_kind: "update",
              event_label: null,
              target_kind: "customer",
              target_id: "c1",
              changes: { phone: { changed: true } },
              ip: null,
              user_agent: null,
            },
          ],
          next_cursor: null,
        },
      }),
    );
    const { wrapper } = await mountApp("/m/crm");
    await wrapper.get("[data-testid=crm-edit-c1]").trigger("click");
    await wrapper.get("[data-testid=crm-field-notes]").setValue("改備註");
    await wrapper.get("[data-testid=crm-form]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/crm/customers/c1", "PATCH");
    expect(header(patch, "If-Match-Record")).toBe("1");
    expect(bodyOf(patch)).toMatchObject({ notes: "改備註" });
    const stale = wrapper.get("[data-testid=crm-stale]");
    expect(stale.text()).toContain("這筆資料剛被 陳美玲 修改了，請重新整理後再改");
    await stale.get("[data-testid=crm-stale-refresh]").trigger("click");
    await settle();
    expect(reloaded).toBe(2);
    expect(wrapper.find("[data-testid=crm-stale]").exists()).toBe(false);
  });

  it("falls back to a generic name when the editor is unknown", async () => {
    const fetchMock = stubApi(
      base({
        "/api/v1/workspace/view": roleView("sales"),
        [FIRST]: { items: [customer("c1")], next_cursor: null },
        "PATCH /api/v1/crm/customers/c1": () =>
          json(409, { error: { code: "record_stale", message: "這筆資料剛被別人修改，請重新整理後再改", detail: { current_version: 2 } } }),
      }),
    );
    const { wrapper } = await mountApp("/m/crm");
    await wrapper.get("[data-testid=crm-edit-c1]").trigger("click");
    await wrapper.get("[data-testid=crm-field-phone]").setValue("02-9999");
    await wrapper.get("[data-testid=crm-form]").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=crm-stale]").text()).toContain("這筆資料剛被其他人修改了，請重新整理後再改");
    // 業務沒有稽核權限，不去讀稽核紀錄
    expect(fetchMock.mock.calls.some((c) => String(c[0]).startsWith("/api/v1/company/audit"))).toBe(false);
  });

  it("archived records leave the list and come back with show-archived", async () => {
    let archived = false;
    const fetchMock = stubApi(
      base({
        [FIRST]: () => json(200, { items: archived ? [customer("c2")] : [customer("c1"), customer("c2")], next_cursor: null }),
        "/api/v1/crm/records?collection=customers&include_archived=true&limit=50": () =>
          json(200, {
            items: [customer("c1", { archived_at: archived ? "2026-11-03T00:00:00Z" : null, row_version: 2 }), customer("c2")],
            next_cursor: null,
          }),
        "POST /api/v1/crm/customers/c1/archive": () => {
          archived = true;
          return json(200, { result: "c1", version: 9 });
        },
        "POST /api/v1/crm/customers/c1/restore": { result: "c1", version: 10 },
      }),
    );
    const { wrapper } = await mountApp("/m/crm");
    expect(wrapper.text()).toContain("客戶c1");
    await wrapper.get("[data-testid=crm-archive-c1]").trigger("click");
    await settle();
    const [arch] = callsTo(fetchMock, "/api/v1/crm/customers/c1/archive");
    expect(header(arch, "If-Match-Record")).toBe("1");
    expect(wrapper.text()).not.toContain("客戶c1");

    await wrapper.get("[data-testid=crm-show-archived]").setValue(true);
    await settle();
    expect(wrapper.text()).toContain("客戶c1");
    expect(wrapper.get("[data-testid=crm-archived-c1]").text()).toContain("已封存");
    await wrapper.get("[data-testid=crm-restore-c1]").trigger("click");
    await settle();
    expect(header(callsTo(fetchMock, "/api/v1/crm/customers/c1/restore")[0], "If-Match-Record")).toBe("2");
  });

  it("creates a customer without a record version", async () => {
    const fetchMock = stubApi(
      base({
        [FIRST]: { items: [], next_cursor: null },
        "POST /api/v1/crm/customers": { result: "c9", version: 2 },
      }),
    );
    const { wrapper } = await mountApp("/m/crm");
    expect(wrapper.text()).toContain("還沒有客戶");
    await wrapper.get("[data-testid=crm-create]").trigger("click");
    await wrapper.get("[data-testid=crm-field-name]").setValue("好客商行");
    await wrapper.get("[data-testid=crm-field-phone]").setValue("02-1234");
    await wrapper.get("[data-testid=crm-form]").trigger("submit");
    await settle();
    const [post] = callsTo(fetchMock, "/api/v1/crm/customers");
    expect(bodyOf(post)).toEqual({ name: "好客商行", phone: "02-1234" });
    expect(header(post, "If-Match-Record")).toBeNull();
  });

  it("search and show-archived restart from the first page; duplicates are dropped", async () => {
    const fetchMock = stubApi(
      base({
        [FIRST]: { items: [customer("c1"), customer("c2")], next_cursor: "cur-2" },
        // 翻頁期間 c2 被修改，又出現在下一頁
        "/api/v1/crm/records?collection=customers&cursor=cur-2&limit=50": { items: [customer("c2"), customer("c3")], next_cursor: null },
        "/api/v1/crm/records?collection=customers&q=%E5%A5%BD&limit=50": { items: [customer("c7")], next_cursor: "cur-q" },
        "/api/v1/crm/records?collection=customers&q=%E5%A5%BD&include_archived=true&limit=50": { items: [customer("c8")], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/m/crm");
    await wrapper.get("[data-testid=crm-load-more]").trigger("click");
    await settle();
    expect(wrapper.findAll("[data-testid=crm-row]").map((r) => r.text().split(/\s/)[0])).toEqual(["客戶c1", "客戶c2", "客戶c3"]);

    await wrapper.get("[data-testid=crm-search]").setValue("好");
    await wrapper.get("form[role=search]").trigger("submit");
    await settle();
    const urls = fetchMock.mock.calls.map((c) => String(c[0]));
    const search = urls.filter((u) => u.includes("q=")).pop() ?? "";
    expect(search).not.toContain("cursor");
    expect(wrapper.findAll("[data-testid=crm-row]")).toHaveLength(1);

    await wrapper.get("[data-testid=crm-show-archived]").setValue(true);
    await settle();
    const archived = fetchMock.mock.calls.map((c) => String(c[0])).filter((u) => u.includes("include_archived")).pop() ?? "";
    expect(archived).not.toContain("cursor");
    expect(wrapper.text()).toContain("客戶c8");
  });

  it("explains 428 record_version_required", async () => {
    stubApi(
      base({
        [FIRST]: { items: [customer("c1")], next_cursor: null },
        "PATCH /api/v1/crm/customers/c1": () => json(428, { error: { code: "record_version_required", message: "請重新整理後再修改這筆資料" } }),
      }),
    );
    const { wrapper } = await mountApp("/m/crm");
    await wrapper.get("[data-testid=crm-edit-c1]").trigger("click");
    await wrapper.get("[data-testid=crm-field-notes]").setValue("x");
    await wrapper.get("[data-testid=crm-form]").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=crm-error]").text()).toContain("請重新整理後再修改這筆資料");
    expect(wrapper.find("[data-testid=crm-stale]").exists()).toBe(false);
  });

  it("roles without crm:write see no write buttons", async () => {
    for (const role of ["warehouse", "bookkeeper"] as const) {
      resetClient();
      stubApi(base({ "/api/v1/workspace/view": roleView(role), [FIRST]: { items: [customer("c1")], next_cursor: null } }));
      const { wrapper } = await mountApp("/m/crm");
      expect(wrapper.findAll("[data-testid=crm-row]")).toHaveLength(1);
      expect(wrapper.find("[data-testid=crm-create]").exists()).toBe(false);
      expect(wrapper.find("[data-testid=crm-edit-c1]").exists()).toBe(false);
      expect(wrapper.find("[data-testid=crm-archive-c1]").exists()).toBe(false);
      wrapper.unmount();
      document.body.innerHTML = "";
    }
  });

  it("a blocked write is not explained with the previous error", async () => {
    stubApi(
      base({
        [FIRST]: { items: [customer("c1")], next_cursor: null },
        "PATCH /api/v1/crm/customers/c1": () =>
          json(409, { error: { code: "record_stale", message: "這筆資料剛被別人修改，請重新整理後再改", detail: { current_version: 2 } } }),
      }),
    );
    const { wrapper } = await mountApp("/m/crm");
    await wrapper.get("[data-testid=crm-edit-c1]").trigger("click");
    await wrapper.get("[data-testid=crm-field-notes]").setValue("x");
    await wrapper.get("[data-testid=crm-form]").trigger("submit");
    await settle();
    expect(wrapper.find("[data-testid=crm-stale]").exists()).toBe(true);
    // 接著有一筆未確認的寫入：這次被擋下，不能沿用上次的「剛被修改」說明
    savePending({ key: "pending-key-1", method: "POST", path: "/api/v1/crm/customers", body: {}, version: 0, companyId: C1, accountId: "a1" });
    const store = useWorkspaceStore();
    store.pending = { key: "pending-key-1", method: "POST", path: "/api/v1/crm/customers", body: {}, version: 0, companyId: C1, accountId: "a1" };
    await wrapper.get("[data-testid=crm-form]").trigger("submit");
    await settle();
    expect(store.lastError).toBeNull();
    expect(wrapper.find("[data-testid=crm-stale]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=crm-error]").text()).toContain("上次操作的結果尚未確認");
  });
});
