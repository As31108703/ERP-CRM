import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "../src/stores/auth";
import { markdownBlocks } from "../src/lib/markdownBlocks";
import MarkdownText from "../src/ui/MarkdownText.vue";
import { bodyOf, callsTo, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { C1, roleView } from "./prodHarness";
import "../src/modules/legal/LegalPage.vue";
import "../src/modules/billing/production/ExportPage.vue";

/** SP6 Task 23：條款頁與同意（註冊、重新同意的畫面、公開頁）。 */

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const DOCS = {
  documents: [
    { kind: "terms", label: "服務條款（後端）", version: 3, effective_at: "2026-11-01T00:00:00Z", scope: "account", request_field: "accept" },
    { kind: "privacy", label: "隱私權政策（後端）", version: 2, effective_at: "2026-11-01T00:00:00Z", scope: "account", request_field: "accept" },
    { kind: "dpa", label: "個資委託處理條款（後端）", version: 1, effective_at: "2026-11-01T00:00:00Z", scope: "company", request_field: "accept_dpa" },
  ],
};

async function fillRegister(wrapper: Awaited<ReturnType<typeof mountApp>>["wrapper"]): Promise<void> {
  await wrapper.get("[data-testid=register-email]").setValue("new@example.com");
  await wrapper.get("[data-testid=register-name]").setValue("陳小華");
  await wrapper.get("[data-testid=register-password]").setValue("一句好記又夠長的密碼喔對吧");
}

describe("register consent", () => {
  it("register shows checkboxes only when documents exist", async () => {
    // 沒有生效的文件：不顯示勾選框，送出內容沒有 accept
    let fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
      "/api/v1/legal": { documents: [] },
      "POST /api/v1/auth/register": () => json(202, { status: "sent" }),
    });
    let mounted = await mountApp("/register");
    expect(mounted.wrapper.find("[data-testid=register-legal]").exists()).toBe(false);
    await fillRegister(mounted.wrapper);
    await mounted.wrapper.get("form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/auth/register")[0])).not.toHaveProperty("accept");
    mounted.wrapper.unmount();
    document.body.innerHTML = "";

    // 有生效的服務條款與隱私權政策：兩個勾選框與連到公開頁的連結（個資委託處理條款不在註冊頁）
    resetClient();
    fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
      "/api/v1/legal": DOCS,
      "POST /api/v1/auth/register": () => json(202, { status: "sent" }),
    });
    mounted = await mountApp("/register");
    const { wrapper } = mounted;
    const boxes = wrapper.findAll("[data-testid=register-legal] input[type=checkbox]");
    expect(boxes).toHaveLength(2);
    expect(wrapper.get("[data-testid=register-legal]").text()).toContain("服務條款（後端）");
    expect(wrapper.get("[data-testid=register-legal]").text()).toContain("隱私權政策（後端）");
    expect(wrapper.find("[data-testid=register-accept-dpa]").exists()).toBe(false);
    const link = wrapper.get("[data-testid=register-legal-link-terms]");
    expect(link.attributes("href")).toContain("/legal/terms");
    expect(link.attributes("target")).toBe("_blank");
    expect(link.attributes("rel")).toContain("noopener");

    // 沒勾選：不送出，說明要勾哪些
    await fillRegister(wrapper);
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/auth/register")).toHaveLength(0);
    expect(wrapper.get("[data-testid=register-error]").text()).toContain("服務條款（後端）");

    await wrapper.get("[data-testid=register-accept-terms]").setValue(true);
    await wrapper.get("[data-testid=register-accept-privacy]").setValue(true);
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/auth/register")[0]).accept).toEqual({ terms: 3, privacy: 2 });
    expect(wrapper.find("[data-testid=register-sent]").exists()).toBe(true);
  });

  it("register re-asks when the backend lists newer versions", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
      // 讀不到清單（例如暫時錯誤）：先不顯示，送出後由 409 的 detail 補上
      "/api/v1/legal": () => json(503, { error: { code: "unavailable", message: "暫時無法使用" } }),
      "POST /api/v1/auth/register": (_u: string, init: RequestInit) =>
        bodyOf([null, init]).accept
          ? json(202, { status: "sent" })
          : json(409, {
              error: {
                code: "legal_acceptance_required",
                message: "請先閱讀並同意「服務條款（後端）」目前的版本",
                detail: { documents: [{ kind: "terms", label: "服務條款（後端）", version: 4, effective_at: "2026-11-20T00:00:00Z", scope: "account", request_field: "accept" }] },
              },
            }),
    });
    const { wrapper } = await mountApp("/register");
    expect(wrapper.find("[data-testid=register-legal]").exists()).toBe(false);
    await fillRegister(wrapper);
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=register-error]").text()).toBe("請先閱讀並同意「服務條款（後端）」目前的版本");
    await wrapper.get("[data-testid=register-accept-terms]").setValue(true);
    await wrapper.get("form").trigger("submit");
    await settle();
    const calls = callsTo(fetchMock, "/api/v1/auth/register");
    expect(bodyOf(calls[1]).accept).toEqual({ terms: 4 });
  });
});

const PENDING = [
  { kind: "terms", label: "服務條款（後端）", version: 3, effective_at: "2026-11-20T00:00:00Z", summary: "新增資料保存期限的說明（後端摘要）" },
  {
    kind: "dpa",
    label: "個資委託處理條款（後端）",
    version: 2,
    effective_at: "2026-11-20T00:00:00Z",
    summary: "新增複委託的雲端主機商（後端摘要）",
    company_id: C1,
    company_name: "好客商行",
  },
];

function ownerView() {
  const view = roleView("owner");
  return { ...view, permissions: [...view.permissions, "company:export"] };
}

describe("re-consent gate", () => {
  it("gate blocks until accept but allows export path", async () => {
    let pending = [...PENDING];
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(200, session({ pending_legal: pending })),
      "/api/v1/workspace/view": ownerView(),
      "/api/v1/company/exports": { explain: "匯出包的說明（後端）", items: [] },
      "POST /api/v1/legal/accept": (_u: string, init: RequestInit) => {
        const body = bodyOf([null, init]);
        pending = pending.filter((p) => p.kind !== body.kind);
        return json(200, { pending_legal: pending });
      },
    });
    const { wrapper, router } = await mountApp("/overview");
    // 主畫面之前先顯示差異摘要與「同意」；主內容（首頁）不顯示
    const gate = wrapper.get("[data-testid=legal-gate]");
    expect(gate.text()).toContain("新增資料保存期限的說明（後端摘要）");
    expect(gate.text()).toContain("新增複委託的雲端主機商（後端摘要）");
    expect(gate.get("[data-testid=legal-gate-company]").text()).toContain("好客商行");
    expect(gate.get("[data-testid=legal-gate-read-terms]").attributes("href")).toContain("/legal/terms");
    expect(wrapper.find("[data-testid=page-production-home]").exists()).toBe(false);
    expect(document.activeElement?.id).toBe("lgate-title");
    expect(gate.get("[data-testid=legal-gate-lead]").text()).toContain("先匯出資料");
    // 閘門擋住主內容時不顯示引導列
    expect(wrapper.find("[data-testid=guide-bar]").exists()).toBe(false);

    // 先去匯出資料：略過同意畫面，到完整資料匯出包；上方留一行提示可以回來同意
    await wrapper.get("[data-testid=legal-gate-export]").trigger("click");
    await settle();
    expect(router.currentRoute.value.name).toBe("company-export");
    expect(wrapper.find("[data-testid=legal-gate]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=page-export]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=legal-gate-band]").text()).toContain("服務條款（後端）");
    // 提示列與其他狀態色帶排在一起：在引導列與通知之前
    const bandEl = wrapper.get("[data-testid=legal-gate-band]").element;
    const notices = wrapper.get(".shell__notices").element;
    expect(bandEl.compareDocumentPosition(notices) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const guide = wrapper.find("[data-testid=guide-bar]");
    if (guide.exists()) expect(bandEl.compareDocumentPosition(guide.element) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(callsTo(fetchMock, "/api/v1/legal/accept")).toHaveLength(0);

    // 回到同意畫面，逐份同意（個資委託處理條款帶公司）；全部同意後主內容恢復
    await wrapper.get("[data-testid=legal-gate-resume]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=page-export]").exists()).toBe(false);
    await wrapper.get("[data-testid=legal-gate-accept-terms]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=legal-gate-item-terms]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=legal-gate]").exists()).toBe(true);
    // 焦點移到下一份的「同意」
    expect(document.activeElement?.getAttribute("data-testid")).toBe("legal-gate-accept-dpa");
    await wrapper.get("[data-testid=legal-gate-accept-dpa]").trigger("click");
    await settle();
    // 全部同意後焦點移到主內容
    expect(document.activeElement?.id).toBe("main");
    const bodies = callsTo(fetchMock, "/api/v1/legal/accept").map(bodyOf);
    expect(bodies).toEqual([
      { kind: "terms", version: 3 },
      { kind: "dpa", version: 2, company_id: C1 },
    ]);
    expect(wrapper.find("[data-testid=legal-gate]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=legal-gate-band]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=page-export]").exists()).toBe(true);
    expect(useAuthStore().pendingLegal).toEqual([]);
  });

  it("gate shows a newer version error verbatim and reloads", async () => {
    let calls = 0;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => {
        calls += 1;
        return json(200, session({ pending_legal: calls === 1 ? [PENDING[0]] : [{ ...PENDING[0], version: 4, summary: "第 4 版摘要（後端）" }] }));
      },
      "/api/v1/workspace/view": ownerView(),
      "POST /api/v1/legal/accept": () =>
        json(409, {
          error: {
            code: "legal_acceptance_required",
            message: "請先閱讀並同意「服務條款（後端）」目前的版本",
            detail: { documents: [{ kind: "terms", label: "服務條款（後端）", version: 4, effective_at: "2026-11-21T00:00:00Z" }] },
          },
        }),
    });
    const { wrapper } = await mountApp("/overview");
    await wrapper.get("[data-testid=legal-gate-accept-terms]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=legal-gate-error]").text()).toBe("請先閱讀並同意「服務條款（後端）」目前的版本");
    expect(wrapper.get("[data-testid=legal-gate]").text()).toContain("第 4 版摘要（後端）");
  });

  it("without export permission the gate offers only reading, agreeing and logout", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session({ pending_legal: [PENDING[0]] }),
      "/api/v1/workspace/view": roleView("sales"),
      "POST /api/v1/auth/logout": { status: "ok" },
    });
    const { wrapper, router } = await mountApp("/overview");
    const gate = wrapper.get("[data-testid=legal-gate]");
    expect(gate.find("[data-testid=legal-gate-export]").exists()).toBe(false);
    // 引言也不提匯出
    expect(gate.get("[data-testid=legal-gate-lead]").text()).not.toContain("匯出");
    expect(gate.find("[data-testid=legal-gate-read-terms]").exists()).toBe(true);
    await gate.get("[data-testid=legal-gate-logout]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/auth/logout")).toHaveLength(1);
    expect(router.currentRoute.value.name).toBe("login");
  });

  it("no pending documents shows no gate", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session({ pending_legal: [] }),
      "/api/v1/workspace/view": ownerView(),
    });
    const { wrapper } = await mountApp("/overview");
    expect(wrapper.find("[data-testid=legal-gate]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=legal-gate-band]").exists()).toBe(false);
  });
});

describe("legal page", () => {
  it("public page renders the backend markdown as text", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
      "/api/v1/legal/terms": {
        kind: "terms",
        label: "服務條款（後端）",
        version: 3,
        effective_at: "2026-11-01T00:00:00Z",
        content_md: "# 第一條\n\n內容 **重要** <img src=x onerror=alert(1)>\n\n- 項目一\n- 項目二",
      },
    });
    const { wrapper, router } = await mountApp("/legal/terms");
    expect(router.currentRoute.value.name).toBe("legal");
    expect(wrapper.get("[data-testid=legal-title]").text()).toBe("服務條款（後端）");
    const content = wrapper.get("[data-testid=page-legal] .md");
    expect(content.get("h2").text()).toBe("第一條");
    expect(content.get("strong").text()).toBe("重要");
    expect(content.findAll("li").map((li) => li.text())).toEqual(["項目一", "項目二"]);
    // HTML 只顯示成文字，不會變成元素
    expect(content.find("img").exists()).toBe(false);
    expect(content.text()).toContain("<img src=x onerror=alert(1)>");
    expect(callsTo(fetchMock, "/api/v1/legal/terms", "GET")).toHaveLength(1);
  });

  it("missing document shows the backend message", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
      "/api/v1/legal/privacy": () => json(404, { error: { code: "legal_missing", message: "目前沒有這份文件（後端）" } }),
    });
    const { wrapper } = await mountApp("/legal/privacy");
    expect(wrapper.get("[data-testid=legal-error]").text()).toBe("目前沒有這份文件（後端）");
  });

  it("self-hosted has no legal page", async () => {
    stubApi({
      "/api/health": { ...PROD_HEALTH, deployment: "self_hosted" },
      "/api/v1/auth/me": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
    });
    const { router } = await mountApp("/legal/terms");
    expect(router.currentRoute.value.name).toBe("login");
  });
});

describe("markdown blocks", () => {
  it("long whitespace and brackets finish quickly", () => {
    const started = performance.now();
    const spaces = " ".repeat(50_000);
    const blocks = markdownBlocks([`# a${spaces}x`, `## 標題 ${spaces}##`, "[".repeat(50_000), `- ${spaces}y`, `${spaces}1)${spaces}`].join("\n\n"));
    expect(performance.now() - started).toBeLessThan(500);
    expect(blocks[0]).toEqual({ type: "heading", level: 2, parts: [{ text: `a${spaces}x`, strong: false }] });
    expect(blocks[1]).toEqual({ type: "heading", level: 3, parts: [{ text: "標題", strong: false }] });
  });


  it("keeps line breaks, numbered lists and unpaired markers as text", () => {
    expect(markdownBlocks("第一行\n第二行\n\n1. 甲\n2. 乙\n\n**未閉合 [網站](https://example.com)")).toEqual([
      { type: "paragraph", parts: [{ text: "第一行\n第二行", strong: false }] },
      { type: "list", ordered: true, items: [[{ text: "甲", strong: false }], [{ text: "乙", strong: false }]] },
      { type: "paragraph", parts: [{ text: "**未閉合 網站（https://example.com）", strong: false }] },
    ]);
    const wrapper = mount(MarkdownText, { props: { source: "[點我](javascript:void0)" } });
    expect(wrapper.find("a").exists()).toBe(false);
    expect(wrapper.text()).toBe("點我（javascript:void0）");
  });
});
