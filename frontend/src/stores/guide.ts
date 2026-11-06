import { defineStore } from "pinia";
import { computed, ref, watch } from "vue";
import { ApiError, get, getMode, preference } from "../api/client";
import type { Guide, GuideStepView } from "../api/types";
import { completionHeading, setupOnly } from "../lib/guide";
import { moduleOfKind, modulePath } from "../lib/records";
import { useWorkspaceStore } from "./workspace";

export const GUIDE_API = {
  state: "/api/v1/guide",
  skip: "/api/v1/guide/skip",
  restart: "/api/v1/guide/restart",
  flow: "/api/v1/guide/flow",
  finish: "/api/v1/guide/finish",
} as const;

/** 換頁時，距離上次讀取引導狀態不到這段時間（毫秒）就不再讀取（見 `refreshOnNavigate`）。 */
export const NAVIGATE_FRESH_MS = 2000;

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

/** 引導結束後在完整首頁顯示一次的完成卡片內容；只存在記憶體，重新整理後不再出現。 */
export interface GuideCompletion {
  heading: string;
  setupOnly: boolean;
}

/** 讀到的引導已全部完成、但仍在引導模式：此時自動結束引導。 */
function readyToFinish(g: Guide | null): boolean {
  return g?.mode === "guided" && g.stage === "done";
}

/**
 * 新手引導狀態。`load()` 在每次工作區 view 重新讀取後執行（由 workspace store 呼叫）；
 * 讀取失敗時 guide 為 null，畫面回到完整選單，不擋住任何操作。
 * 寫入走偏好端點（只帶 CSRF），不改變工作區版本。
 * 兩段都走完（stage 為 done）時自動呼叫 finish 解鎖（設計 §5.4），不需要使用者再按按鈕。
 */
export const useGuideStore = defineStore("guide", () => {
  const guide = ref<Guide | null>(null);
  const busy = ref(false);
  const error = ref("");
  const completion = ref<GuideCompletion | null>(null);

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
  // 最近一次開始讀取的時間與進行中的讀取數：換頁時的重新讀取據此略過剛讀過的狀態
  let startedAt = 0;
  let inflight = 0;

  /** 有可讀引導的對象：模擬模式是工作區，正式模式是目前公司（view 已讀到）。 */
  function hasTarget(): boolean {
    const ws = useWorkspaceStore();
    return getMode() === "production" ? Boolean(ws.companyView) : Boolean(ws.view?.workspace);
  }

  async function load(): Promise<void> {
    const ticket = ++seq;
    startedAt = Date.now();
    if (!hasTarget()) {
      guide.value = null;
      completion.value = null;
      return;
    }
    let next: Guide | null = null;
    inflight++;
    try {
      const data = await get<unknown>(GUIDE_API.state);
      next = isGuide(data) ? data : null;
    } catch {
      next = null;
    } finally {
      inflight--;
    }
    // 較晚發出的讀取已經回來時，丟棄這次的結果。
    if (ticket === seq) guide.value = next;
  }

  /**
   * 換頁時重新讀取引導狀態：背景作業（例如門市銷售匯入由背景程式寫入）完成的步驟不經過
   * store.run，要靠換頁讀到。寫入成功後 workspace store 已經讀過一次，緊接著的換頁（例如建立
   * 單據後進入單據頁）不再重複讀取：正在讀取，或距離上次開始讀取不到 `freshMs` 時略過。
   */
  async function refreshOnNavigate(freshMs = NAVIGATE_FRESH_MS): Promise<void> {
    if (inflight > 0 || Date.now() - startedAt < freshMs) return;
    await load();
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
      const message = error.value;
      // 409（例如流程不在可選清單、尚未完成）代表畫面上的狀態已過期，重新讀取。
      if (err instanceof ApiError && err.status === 409) {
        await load();
        error.value = message;
      }
      // 403（例如另一個分頁清除了工作區，CSRF 已失效）：重新讀取整個工作區，取得新的 CSRF 與狀態。
      if (err instanceof ApiError && err.status === 403) {
        await useWorkspaceStore().refresh();
        error.value = message;
      }
      return null;
    } finally {
      busy.value = false;
    }
  }

  const skip = () => write(GUIDE_API.skip);
  const chooseFlow = (id: string) => write(GUIDE_API.flow, { flow: id });

  async function restart(): Promise<Guide | null> {
    completion.value = null;
    return write(GUIDE_API.restart);
  }

  /** 結束引導；成功進入完整模式時記下完成卡片（依結束前的引導判斷文案）。 */
  async function finish(): Promise<Guide | null> {
    const before = guide.value;
    const result = await write(GUIDE_API.finish);
    if (result?.mode === "full" && before && readyToFinish(before)) {
      completion.value = { heading: completionHeading(before), setupOnly: setupOnly(before) };
    }
    return result;
  }

  function dismissCompletion(): void {
    completion.value = null;
  }

  /**
   * 自動解鎖：每進入一次「引導中且已完成」只送一次 finish。失敗（例如 409）時維持目前狀態，
   * 重新讀取後仍是 done 也不再重送；離開這個狀態（解鎖、重新開啟引導）後才重新計算。
   */
  let autoFinishing = false;
  watch(guide, (g) => {
    if (!readyToFinish(g)) {
      autoFinishing = false;
      return;
    }
    if (autoFinishing) return;
    autoFinishing = true;
    void finish();
  });

  /** 換帳號、換公司或登出時丟掉上一份引導狀態；進行中的讀取結果也一併作廢。 */
  function reset(): void {
    seq++;
    guide.value = null;
    error.value = "";
    completion.value = null;
    busy.value = false;
  }

  return {
    reset,
    guide,
    busy,
    error,
    completion,
    active,
    currentStep,
    stepPath,
    load,
    refreshOnNavigate,
    skip,
    restart,
    chooseFlow,
    finish,
    dismissCompletion,
  };
});
