import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { einvBase, EINV_PERMS } from "./einvoiceHarness";
import "../src/modules/einvoice/production/TracksPage.vue";
import "../src/modules/einvoice/production/ChannelModesPage.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/einvoice";
type Obj = Record<string, unknown>;

function track(over: Obj = {}): Obj {
  return {
    period: "11512",
    period_label: "115年11-12月（後端）",
    track: "ZZ",
    start_no: 0,
    end_no: 49,
    status: "in_use",
    status_label: "使用中（後端）",
    usable: true,
    used_count: 46,
    remaining: 4,
    low: true,
    estimated_run_out: "2026-11-20",
    enough_for_period: false,
    run_out_label: "依最近 14 天的開立量，預估 11 月 20 日用完（後端）",
    ...over,
  };
}

function tracks(over: Obj = {}): Obj {
  return {
    items: [track(), track({ period: "11602", period_label: "116年1-2月（後端）", track: "AB", start_no: 100, end_no: 149, used_count: 0, remaining: 50, low: false, estimated_run_out: null, run_out_label: null })],
    synced_at: "2026-11-06T09:00:00+08:00",
    warnings: [{ code: "track_low", period: "11512", label: "115年11-12月的字軌只剩 4 張，少於一成；請向國稅局申請增加配號（後端）" }],
    actions: { sync: true, add: true },
    ...over,
  };
}

function shopee(over: Obj = {}): Obj {
  return {
    channel_account_id: "ch1",
    name: "蝦皮主店",
    kind: "shopee",
    kind_label: "蝦皮（後端）",
    mode: "self_issue",
    mode_label: "自行開立（後端）",
    responsibility: "merchant",
    responsibility_label: "由你開立（後端）",
    issuer_label: null,
    upcoming: null,
    options: [
      { mode: "self_issue", label: "自行開立（每筆訂單由你開發票給買家）（後端）" },
      { mode: "shopee_collect_and_remit", label: "蝦皮代收轉付（蝦皮開給買家，你每月開一張給蝦皮）（後端）" },
    ],
    history: [],
    actions: { update: true },
    ...over,
  };
}

describe("einvoice tracks", () => {
  it("low track warning", async () => {
    stubApi(einvBase({ [`${API}/tracks`]: tracks() }));
    const { wrapper } = await mountApp("/erp/einvoice/tracks");
    expect(wrapper.get("[data-testid=tracks-warning-track_low]").text()).toBe("115年11-12月的字軌只剩 4 張，少於一成；請向國稅局申請增加配號（後端）");
    expect(wrapper.get("[data-testid=tracks-how-to]").text()).toContain("怎麼申請增加字軌");
    const current = wrapper.get("[data-testid=tracks-period-11512]");
    expect(current.text()).toContain("115年11-12月（後端）");
    expect(current.text()).toContain("00000000–00000049");
    expect(current.get("[data-testid=tracks-remaining]").text()).toBe("4");
    expect(wrapper.get("[data-testid=tracks-runout-11512]").text()).toBe("依最近 14 天的開立量，預估 11 月 20 日用完（後端）");
    // 下期另外一組
    expect(wrapper.get("[data-testid=tracks-period-11602]").text()).toContain("116年1-2月（後端）");
  });

  it("no low warning and actions follow backend", async () => {
    stubApi(einvBase({ [`${API}/tracks`]: tracks({ items: [track({ low: false, remaining: 40 })], warnings: [], actions: { sync: false, add: false } }) }));
    const { wrapper } = await mountApp("/erp/einvoice/tracks");
    expect(wrapper.find("[data-testid=tracks-how-to]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=tracks-sync]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=tracks-add-form]").exists()).toBe(false);
  });

  it("setup link only with manage permission", async () => {
    stubApi(einvBase({ [`${API}/tracks`]: tracks() }));
    const first = await mountApp("/erp/einvoice/tracks");
    expect(first.wrapper.get("[data-testid=tracks-setup-link]").attributes("href")).toContain("/erp/einvoice/setup");
    first.wrapper.unmount();
    document.body.innerHTML = "";
    resetClient();
    stubApi(einvBase({ [`${API}/tracks`]: tracks() }, EINV_PERMS.filter((p) => p !== "einvoice:manage")));
    const second = await mountApp("/erp/einvoice/tracks");
    expect(second.wrapper.find("[data-testid=page-einv-tracks]").exists()).toBe(true);
    expect(second.wrapper.find("[data-testid=tracks-setup-link]").exists()).toBe(false);
  });

  it("add track validation message from backend", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/tracks`]: tracks(),
        [`POST ${API}/tracks`]: err(422, "track_range_invalid", "起始號碼尾數要是 00 或 50，結束號碼尾數要是 49 或 99（綠界以 50 張為一組）（後端）"),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/tracks");
    await wrapper.get("[data-testid=tracks-add-track]").setValue("zz");
    await wrapper.get("[data-testid=tracks-add-start]").setValue("00000010");
    await wrapper.get("[data-testid=tracks-add-end]").setValue("00000049");
    await wrapper.get("[data-testid=tracks-add-form]").trigger("submit");
    await settle();
    const calls = callsTo(fetchMock, `${API}/tracks`);
    expect(calls).toHaveLength(1);
    const body = bodyOf(calls[0]);
    expect(body).toMatchObject({ track: "ZZ", start_no: 10, end_no: 49 });
    expect(String(body.period)).toMatch(/^\d{3}(0[2468]|1[02])$/);
    expect(wrapper.get("[data-testid=tracks-error]").text()).toBe("起始號碼尾數要是 00 或 50，結束號碼尾數要是 49 或 99（綠界以 50 張為一組）（後端）");
  });

  it("sync shows warnings from the write response", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/tracks`]: tracks(),
        [`POST ${API}/tracks/sync`]: { result: "c1", warnings: [{ code: "track_not_set", label: "有 1 段字軌財政部已配號，尚未在加值中心設定（後端）" }] },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/tracks");
    await wrapper.get("[data-testid=tracks-sync]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/tracks/sync`)[0])).toEqual({});
    expect(wrapper.findAll("[data-testid=tracks-notice]").map((n) => n.text())).toEqual(["已向加值中心同步字軌。", "有 1 段字軌財政部已配號，尚未在加值中心設定（後端）"]);
  });

  it("channel mode change explains not retroactive", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/channel-modes`]: { items: [shopee(), shopee({ channel_account_id: "ch2", name: "官網", kind: "website", kind_label: "官網（後端）", options: [{ mode: "self_issue", label: "自行開立（後端）" }], actions: { update: false } })] },
        [`POST ${API}/channel-modes`]: { result: "m1", warnings: [] },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/channel-modes");
    const row = wrapper.get("[data-testid=mode-ch1]");
    expect(row.get("[data-testid=mode-current]").text()).toBe("自行開立（後端）");
    // 只有一種模式（或沒有權限）的通路不能改
    expect(wrapper.get("[data-testid=mode-ch2]").find("form").exists()).toBe(false);
    expect(row.find("[data-testid=mode-explain]").exists()).toBe(false);

    const option = row.get("[data-testid=mode-option-shopee_collect_and_remit]");
    expect(option.element.closest("label")?.textContent).toContain("蝦皮代收轉付（蝦皮開給買家，你每月開一張給蝦皮）（後端）");
    await option.setValue(true);
    await settle();
    expect(row.get("[data-testid=mode-explain]").text()).toMatch(/^從 \d{4}-\d{2}-\d{2} \d{2}:\d{2} 之後成立的訂單適用，之前的不受影響。$/);
    await row.get("[data-testid=mode-effective]").setValue("2026-12-01T00:00");
    await settle();
    expect(row.get("[data-testid=mode-explain]").text()).toBe("從 2026-12-01 00:00 之後成立的訂單適用，之前的不受影響。");
    await row.get("form").trigger("submit");
    await settle();
    const calls = callsTo(fetchMock, `${API}/channel-modes`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ channel_account_id: "ch1", invoice_mode: "shopee_collect_and_remit", effective_from: "2026-12-01T00:00" });
  });

  it("channel mode without effective time sends none and shows backend warnings", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/channel-modes`]: { items: [shopee({ upcoming: { mode: "self_issue", mode_label: "自行開立（後端）", effective_from: "2027-01-01T00:00:00+08:00" } })] },
        [`POST ${API}/channel-modes`]: { result: "m1", warnings: [{ code: "channel_mode_scheduled", label: "已排定 2027-01-01 00:00 起改為「自行開立」，那時仍會切換（後端）" }] },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/channel-modes");
    expect(wrapper.get("[data-testid=mode-upcoming]").text()).toBe("2027-01-01 00:00 起改為「自行開立（後端）」");
    await wrapper.get("[data-testid=mode-option-shopee_collect_and_remit]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=mode-ch1] form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/channel-modes`)[0])).toEqual({ channel_account_id: "ch1", invoice_mode: "shopee_collect_and_remit" });
    expect(wrapper.findAll("[data-testid=mode-notice]").map((n) => n.text())).toContain("已排定 2027-01-01 00:00 起改為「自行開立」，那時仍會切換（後端）");
  });

  it("choosing the current mode cancels a scheduled change", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/channel-modes`]: { items: [shopee({ upcoming: { mode: "shopee_collect_and_remit", mode_label: "蝦皮代收轉付（後端）", effective_from: "2026-12-01T00:00:00+08:00" } })] },
        [`POST ${API}/channel-modes`]: { result: "m2", warnings: [] },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/channel-modes");
    // 預設停在排定的模式，什麼都不用送
    expect((wrapper.get("[data-testid=mode-option-shopee_collect_and_remit]").element as HTMLInputElement).checked).toBe(true);
    expect(wrapper.find("[data-testid=mode-save]").exists()).toBe(false);
    await wrapper.get("[data-testid=mode-option-self_issue]").setValue(true);
    await settle();
    expect(wrapper.get("[data-testid=mode-cancel-explain]").text()).toBe("取消 2026-12-01 00:00 起改為「蝦皮代收轉付（後端）」的排定，維持「自行開立（後端）」。");
    await wrapper.get("[data-testid=mode-ch1] form").trigger("submit");
    await settle();
    // 以同一個生效時間設定目前的模式（後端以最後設定的為準）
    expect(bodyOf(callsTo(fetchMock, `${API}/channel-modes`)[0])).toEqual({ channel_account_id: "ch1", invoice_mode: "self_issue", effective_from: "2026-12-01T00:00:00+08:00" });
    expect(wrapper.findAll("[data-testid=mode-notice]").map((n) => n.text())).toContain("已取消 2026-12-01 00:00 起的排定變更。");
  });

  it("channel mode error shown verbatim", async () => {
    stubApi(
      einvBase({
        [`${API}/channel-modes`]: { items: [shopee()] },
        [`POST ${API}/channel-modes`]: err(422, "channel_mode_invalid", "生效時間不能早於現在（後端）"),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/channel-modes");
    await wrapper.get("[data-testid=mode-option-shopee_collect_and_remit]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=mode-ch1] form").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=mode-error]").text()).toBe("生效時間不能早於現在（後端）");
  });
});
