import { defineStore } from "pinia";
import { computed, ref } from "vue";
import {
  ApiError,
  get,
  getCompanyId,
  getMode,
  mutate,
  retryPending,
  setCsrf,
  setSession,
  upload as uploadRequest,
  type MutateOptions,
  type UploadHandlers,
} from "../api/client";
import { readPending, type MutateMethod, type PendingOperation } from "../api/pending";
import type { MutationResult, ProductionView, TemplatesResponse, Workbench, WorkspaceView } from "../api/types";
import { authErrorMessage } from "../lib/authErrors";
import { useGuideStore } from "./guide";

export const API = {
  view: "/api/v1/workspace/view",
  templates: "/api/templates",
  workbench: "/api/v1/workbench",
} as const;

export const DESIGN_PREVIEW_BLOCKED = "請先套用或取消外觀試看，再進行資料操作。";
export const PENDING_BLOCKED = "上次操作的結果尚未確認，請先按「確認原操作結果」。";
export const BUSY_BLOCKED = "上一個操作仍在處理中，請稍候。";
export const NO_VIEW_BLOCKED = "尚未取得工作區狀態，請按「重新讀取」。";
export const SAVED_MESSAGE = "已儲存模擬操作。";
export const SAVED_PRODUCTION_MESSAGE = "已儲存。";
export const RECOVERED_MESSAGE = "已確認並恢復原操作。";

function messageOf(err: unknown): string {
  // 正式模式的帳號／公司錯誤改用白話說明（模擬模式維持原本的訊息）
  if (getMode() === "production") return authErrorMessage(err);
  if (err instanceof ApiError) return err.message;
  return "發生未預期的錯誤，請重新讀取。";
}

/** 讀取尚未上線（404）的端點時視為「暫不可用」，回傳 null，不讓整頁失敗。 */
async function optional<T>(path: string): Promise<T | null> {
  try {
    return await get<T>(path);
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) return null;
    throw err;
  }
}

export const useWorkspaceStore = defineStore("workspace", () => {
  const view = ref<WorkspaceView | null>(null);
  /** 正式模式的 view（公司、角色、權限、模組、引導與 csrf）；模擬模式一律為 null，`view` 則相反。 */
  const companyView = ref<ProductionView | null>(null);
  const templates = ref<TemplatesResponse | null>(null);
  const workbench = ref<Workbench | null>(null);
  const busy = ref(false);
  const pending = ref<PendingOperation | null>(readPending());
  const error = ref("");
  const message = ref("");
  const loaded = ref(false);
  const designPreview = ref(false);
  /** 最近一次寫入失敗的錯誤物件（成功或重新送出時清除），頁面依錯誤碼顯示自己的說明。 */
  const lastError = ref<unknown>(null);

  const hasWorkspace = computed(() => Boolean(view.value?.workspace));
  /**
   * 已讀取過但沒有 view（請求失敗）：狀態未知，不能當成「沒有工作區」導向 /build，
   * 由 App 顯示錯誤與「重新讀取」。
   */
  const loadFailed = computed(
    () => loaded.value && (getMode() === "production" ? companyView.value === null : view.value === null),
  );

  let firstLoad: Promise<void> | null = null;
  /** 正式模式 view 讀取的世代；reset() 時加一，讓進行中的讀取結果作廢。 */
  let generation = 0;
  /** 換帳號、登出或換公司時丟掉了未確認的寫入：提示使用者先檢查資料（reset 不清掉它）。 */
  const pendingDropped = ref(false);

  /**
   * view 是寫入所需的 csrf／版本號來源，必須獨立套用：templates 或 workbench 失敗時
   * 只記錄錯誤，不得丟棄 view。沒有工作區時不讀 workbench。
   */
  async function refresh(): Promise<void> {
    if (getMode() === "production") return refreshProduction();
    const failures: unknown[] = [];
    try {
      const [v, t] = await Promise.allSettled([
        optional<WorkspaceView>(API.view),
        optional<TemplatesResponse>(API.templates),
      ]);
      if (v.status === "fulfilled") {
        view.value = v.value;
        if (v.value) setSession({ csrf: v.value.csrf, version: v.value.version });
      } else {
        failures.push(v.reason);
      }
      if (t.status === "fulfilled") templates.value = t.value;
      else failures.push(t.reason);

      // 引導狀態跟著每次 view 重新讀取；load() 不會丟出錯誤，失敗時回到完整選單。
      const guide = useGuideStore().load();
      if (view.value?.workspace) {
        try {
          workbench.value = await optional<Workbench>(API.workbench);
        } catch (err) {
          workbench.value = null;
          failures.push(err);
        }
      } else {
        workbench.value = null;
      }
      await guide;
      error.value = failures.length ? messageOf(failures[0]) : "";
    } finally {
      pending.value = readPending();
      loaded.value = true;
    }
  }

  /**
   * 正式模式：view 只有公司資料與 csrf（沒有快照與版本號），不讀 workbench。
   * 請求由 api client 帶上目前公司的 `X-Company-Id`。
   */
  async function refreshProduction(): Promise<void> {
    // 送出時記下世代與公司；回來時已 reset() 或已換公司就丟掉，不覆寫 csrf 與 companyView
    const gen = ++generation;
    const company = getCompanyId();
    const current = () => gen === generation && getCompanyId() === company;
    try {
      const [v, t] = await Promise.allSettled([get<ProductionView>(API.view), optional<TemplatesResponse>(API.templates)]);
      if (!current()) return;
      const failures: unknown[] = [];
      if (v.status === "fulfilled" && v.value) {
        companyView.value = v.value;
        setCsrf(v.value.csrf);
      } else {
        companyView.value = null;
        if (v.status === "rejected") failures.push(v.reason);
      }
      if (t.status === "fulfilled") templates.value = t.value;
      else failures.push(t.reason);
      workbench.value = null;
      await useGuideStore().load();
      if (!current()) return;
      error.value = failures.length ? messageOf(failures[0]) : "";
    } finally {
      if (current()) {
        pending.value = readPending();
        loaded.value = true;
      }
    }
  }


  /** 第一次讀取完成前，路由守衛等待這個 promise，避免在狀態未知時誤導向。 */
  async function ready(): Promise<void> {
    // 讀取途中被 reset()（例如換公司）作廢時，以新的狀態重新讀取
    while (!loaded.value) {
      // 正式模式沒有目前公司（已登出、工作階段失效）時沒有東西可讀
      if (getMode() === "production" && !getCompanyId()) return;
      const load = (firstLoad ??= refresh());
      await load;
      if (!loaded.value && firstLoad === load) firstLoad = null;
    }
  }


  /** 由外觀設定（Task 20 的 preferences store）在試看開始／結束時呼叫。 */
  function setDesignPreview(active: boolean): void {
    designPreview.value = active;
  }

  /**
   * 表單對話框的停用原因（外觀試看中、上次操作未確認）；處理中由各表單的 busy 狀態另外呈現。
   * 行政表單與各模組的命令表單共用這一個來源。
   */
  const formBlockedReason = computed(() => {
    if (designPreview.value) return DESIGN_PREVIEW_BLOCKED;
    if (pending.value) return PENDING_BLOCKED;
    return "";
  });

  function blockedReason(): string | null {
    if (designPreview.value) return DESIGN_PREVIEW_BLOCKED;
    if (busy.value) return BUSY_BLOCKED;
    if (pending.value) return PENDING_BLOCKED;
    if (getMode() === "production" ? !companyView.value : !view.value) return NO_VIEW_BLOCKED;
    return null;
  }

  /**
   * 寫入的共用流程：標記處理中、成功後顯示訊息並重新讀取；失敗時顯示錯誤、
   * 重讀 pending，遇到 409／412 也重新讀取以取得最新版本號。
   */
  async function execute<T>(call: () => Promise<T>, success: string, local = false): Promise<T | null> {
    busy.value = true;
    error.value = "";
    message.value = "";
    lastError.value = null;
    try {
      const result = await call();
      pending.value = readPending();
      message.value = success;
      await refresh();
      return result;
    } catch (err) {
      lastError.value = err;
      // local：錯誤由頁面自己說明（`lastError`），不放進全域通知
      if (!local) error.value = messageOf(err);
      pending.value = readPending();
      if (err instanceof ApiError && (err.status === 409 || err.status === 412)) {
        await refresh();
        if (!local) error.value = messageOf(err);
      }
      return null;
    } finally {
      busy.value = false;
    }
  }

  /**
   * `options.recordVersion`：正式模式修改既有紀錄時的 row_version（送 `If-Match-Record`）。
   * `options.localError`：失敗時不放進全域通知，由頁面以 `lastError` 自行說明。
   */
  async function run<T = MutationResult>(
    method: MutateMethod,
    path: string,
    body: unknown,
    options?: MutateOptions & { localError?: boolean },
  ): Promise<T | null> {
    const blocked = blockedReason();
    if (blocked) {
      // 被擋下不是這次寫入的錯誤：清掉上一次的錯誤物件，頁面改以 error 說明原因
      lastError.value = null;
      error.value = blocked;
      return null;
    }
    const saved = getMode() === "production" ? SAVED_PRODUCTION_MESSAGE : SAVED_MESSAGE;
    const { localError = false, ...mutateOptions } = options ?? {};
    return execute(() => mutate<T>(method, path, body, mutateOptions), saved, localError);
  }

  /** 大型寫入（備份匯入）：與 run 相同的鎖定與重新讀取規則，另外回報上傳進度。 */
  async function upload<T = MutationResult>(
    path: string,
    body: unknown,
    handlers: UploadHandlers = {},
    success = SAVED_MESSAGE,
  ): Promise<T | null> {
    const blocked = blockedReason();
    if (blocked) {
      // 被擋下不是這次寫入的錯誤：清掉上一次的錯誤物件，頁面改以 error 說明原因
      lastError.value = null;
      error.value = blocked;
      return null;
    }
    return execute(() => uploadRequest<T>("POST", path, body, handlers), success);
  }

  /** 以同一把 key 重送上次未確認的操作。 */
  async function retry<T = MutationResult>(): Promise<T | null> {
    if (busy.value) return null;
    return execute(() => retryPending<T>(), RECOVERED_MESSAGE);
  }

  function dismissPendingDropped(): void {
    pendingDropped.value = false;
  }

  function dismissMessage(): void {
    message.value = "";
  }

  /** 切換公司或登出時丟掉上一家公司的資料，下次 ready() 重新讀取。 */
  function reset(options: { droppedPending?: boolean } = {}): void {
    generation++;
    if (options.droppedPending) pendingDropped.value = true;
    pending.value = readPending();
    view.value = null;
    companyView.value = null;
    workbench.value = null;
    error.value = "";
    message.value = "";
    lastError.value = null;
    loaded.value = false;
    firstLoad = null;
  }

  return {
    view,
    companyView,
    pendingDropped,
    templates,
    workbench,
    busy,
    pending,
    error,
    message,
    loaded,
    designPreview,
    lastError,
    hasWorkspace,
    loadFailed,
    refresh,
    ready,
    run,
    upload,
    retry,
    blockedReason,
    formBlockedReason,
    setDesignPreview,
    dismissMessage,
    dismissPendingDropped,
    reset,
  };
});
