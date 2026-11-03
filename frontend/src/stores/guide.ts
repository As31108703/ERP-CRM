import { defineStore } from "pinia";
import { computed, ref } from "vue";
import { ApiError, get, preference } from "../api/client";
import type { Guide, GuideStepView } from "../api/types";
import { moduleOfKind, modulePath } from "../lib/records";
import { useWorkspaceStore } from "./workspace";

export const GUIDE_API = {
  state: "/api/v1/guide",
  skip: "/api/v1/guide/skip",
  restart: "/api/v1/guide/restart",
  flow: "/api/v1/guide/flow",
  finish: "/api/v1/guide/finish",
} as const;

/** 引導的首頁；沒有自己模組頁的步驟（例如「建立工作區」）也回到這裡。 */
export const GUIDE_HOME = "/overview";

/** 只接受形狀正確的回應；其他內容（例如舊後端或代理的錯誤頁）一律視為沒有引導。 */
function isGuide(data: unknown): data is Guide {
  if (!data || typeof data !== "object") return false;
  const g = data as Partial<Guide>;
  return (g.mode === "guided" || g.mode === "full") && Array.isArray(g.steps) && Array.isArray(g.available_flows);
}

function messageOf(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  return "發生未預期的錯誤，請重新讀取。";
}

/**
 * 新手引導狀態。`load()` 在每次工作區 view 重新讀取後執行（由 workspace store 呼叫）；
 * 讀取失敗時 guide 為 null，畫面回到完整選單，不擋住任何操作。
 * 寫入走偏好端點（只帶 CSRF），不改變工作區版本。
 */
export const useGuideStore = defineStore("guide", () => {
  const guide = ref<Guide | null>(null);
  const busy = ref(false);
  const error = ref("");

  const active = computed(() => guide.value?.mode === "guided");
  const currentStep = computed<GuideStepView | null>(() => {
    const g = guide.value;
    if (!g || g.mode !== "guided" || !g.current) return null;
    return g.steps.find((s) => s.id === g.current) ?? null;
  });

  /**
   * 步驟對應的頁面。有紀錄種類時依 `moduleOfKind(kind, modules)` 決定（例如報價在啟用服務模組時
   * 歸到服務頁），與搜尋、釘選前往紀錄的規則一致；沒有種類時用步驟的 `module`。
   * 沒有模組的步驟（例如「建立工作區」）或模組未啟用時沒有自己的頁面，回到引導首頁。
   */
  function stepPath(step: GuideStepView): string {
    const modules = useWorkspaceStore().view?.workspace?.modules ?? [];
    const module = (step.kind !== null && moduleOfKind(step.kind, modules)) || step.module;
    return module && modules.includes(module) ? modulePath(module) : GUIDE_HOME;
  }

  let seq = 0;

  async function load(): Promise<void> {
    const ticket = ++seq;
    if (!useWorkspaceStore().view?.workspace) {
      guide.value = null;
      return;
    }
    let next: Guide | null = null;
    try {
      const data = await get<unknown>(GUIDE_API.state);
      next = isGuide(data) ? data : null;
    } catch {
      next = null;
    }
    // 較晚發出的讀取已經回來時，丟棄這次的結果。
    if (ticket === seq) guide.value = next;
  }

  async function write(path: string, body: Record<string, unknown> = {}): Promise<Guide | null> {
    busy.value = true;
    error.value = "";
    try {
      const data = await preference<unknown>("POST", path, body);
      seq++; // 寫入結果比進行中的讀取新
      guide.value = isGuide(data) ? data : null;
      return guide.value;
    } catch (err) {
      error.value = messageOf(err);
      // 409（例如流程不在可選清單、尚未完成）代表畫面上的狀態已過期，重新讀取。
      if (err instanceof ApiError && err.status === 409) {
        const message = error.value;
        await load();
        error.value = message;
      }
      return null;
    } finally {
      busy.value = false;
    }
  }

  const skip = () => write(GUIDE_API.skip);
  const restart = () => write(GUIDE_API.restart);
  const chooseFlow = (id: string) => write(GUIDE_API.flow, { flow: id });
  const finish = () => write(GUIDE_API.finish);

  return { guide, busy, error, active, currentStep, stepPath, load, skip, restart, chooseFlow, finish };
});
