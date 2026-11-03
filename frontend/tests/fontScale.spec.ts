import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createMemoryHistory, createRouter } from "vue-router";

const KEY = "erpcrm.font-scale.v1";
const rootScale = () => document.documentElement.style.getPropertyValue("--font-scale");

async function prefsStore() {
  const { usePreferencesStore } = await import("../src/stores/preferences");
  return usePreferencesStore();
}

describe("fontScale", () => {
  beforeEach(() => {
    vi.resetModules();
    setActivePinia(createPinia());
    window.localStorage.clear();
    document.documentElement.style.removeProperty("--font-scale");
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    document.body.innerHTML = "";
  });

  it("defaults to md when storage empty or invalid", async () => {
    const cases: (string | null)[] = [
      null,
      "{不是 JSON",
      JSON.stringify({ version: 1, scale: "huge" }),
      JSON.stringify({ version: 2, scale: "lg" }),
      JSON.stringify(["lg"]),
      JSON.stringify("lg"),
      "x".repeat(300),
    ];
    for (const raw of cases) {
      vi.resetModules();
      setActivePinia(createPinia());
      window.localStorage.clear();
      if (raw !== null) window.localStorage.setItem(KEY, raw);
      const prefs = await prefsStore();
      expect(prefs.fontScale, String(raw)).toBe("md");
      expect(rootScale()).toBe("1");
    }

    vi.resetModules();
    setActivePinia(createPinia());
    window.localStorage.setItem(KEY, JSON.stringify({ version: 1, scale: "lg" }));
    const prefs = await prefsStore();
    expect(prefs.fontScale).toBe("lg");
    expect(rootScale()).toBe("1.12");
  });

  it("setFontScale persists and sets root variable", async () => {
    const prefs = await prefsStore();
    prefs.setFontScale("xl");
    expect(prefs.fontScale).toBe("xl");
    expect(window.localStorage.getItem(KEY)).toBe('{"version":1,"scale":"xl"}');
    expect(rootScale()).toBe("1.25");

    prefs.setFontScale("sm");
    expect(rootScale()).toBe("0.9");
    // 未知值不接受
    prefs.setFontScale("giant" as never);
    expect(prefs.fontScale).toBe("sm");
    // 字級不寫進既有的介面偏好鍵
    expect(window.localStorage.getItem("erpcrm.interface.v1")).toBeNull();
  });

  it("storage errors fall back silently", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const prefs = await prefsStore();
    expect(prefs.fontScale).toBe("md");
    expect(() => prefs.setFontScale("lg")).not.toThrow();
    expect(prefs.fontScale).toBe("lg");
    expect(rootScale()).toBe("1.12");
    expect(prefs.persisted).toBe(false);
  });

  it("picker lists four options", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 404 })));
    const CommandBar = (await import("../src/ui/CommandBar.vue")).default;
    const prefs = await prefsStore();
    const spy = vi.spyOn(prefs, "setFontScale");
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: "/:rest(.*)*", component: { render: () => null } }],
    });
    await router.push("/build");
    await router.isReady();
    const wrapper = mount(CommandBar, { global: { plugins: [router] }, attachTo: document.body });

    const toggle = wrapper.findAll("button").find((b) => b.text().includes("外觀"))!;
    await toggle.trigger("click");
    const group = wrapper.get("[role=group][aria-label=字級]");
    const buttons = group.findAll("button");
    expect(buttons.map((b) => b.text())).toEqual(["小", "標準", "大", "特大"]);
    expect(buttons[1].attributes("aria-pressed")).toBe("true");

    await buttons[3].trigger("click");
    expect(spy).toHaveBeenCalledWith("xl");
    expect(prefs.fontScale).toBe("xl");
    expect(buttons[3].attributes("aria-pressed")).toBe("true");
    wrapper.unmount();
  });
});
