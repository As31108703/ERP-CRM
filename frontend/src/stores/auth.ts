import { defineStore } from "pinia";
import { computed, ref } from "vue";
import {
  accountPost,
  accountWrite,
  ApiError,
  dropPending,
  get,
  setAccountId,
  setCompanyId,
  setCsrf,
  setMode,
  setSessionId,
  setSupportGrant,
} from "../api/client";
import type {
  AppMode,
  AuthAccount,
  CompanySummary,
  Deployment,
  FirmSummary,
  HealthResponse,
  PendingLegal,
  SessionPayload,
  SupportSessionInfo,
  SupportSessionStarted,
} from "../api/types";
import { safeSession } from "../lib/storage";
import { clearSupport, readSupport, saveSupport } from "../lib/supportMode";
import { useGuideStore } from "./guide";
import { useWorkspaceStore } from "./workspace";

/**
 * 記帳士失去存取權的客戶公司（`帳號:公司`，存在這個分頁）。只有事務所的帳號沒有別家公司可以
 * 切換，後端仍記著那家公司；重新整理時不再自動進入它，避免每次都先撞到 company_missing。
 */
const LOST_KEY = "erpcrm.lostCompany.v1";

function lostMarker(accountId: string | null | undefined, companyId: string | null | undefined): string | null {
  return accountId && companyId ? `${accountId}:${companyId}` : null;
}

/** 登入狀態暫時無法確認（後端 5xx、429 或網路錯誤）時的說明；這時不把使用者送去登入頁。 */
export const CHECK_FAILED = "無法確認登入狀態，請重新讀取";
/** 支援檢視結束（授權到期、被撤銷或閒置太久）時的說明。 */
export const SUPPORT_ENDED = "支援檢視已結束：授權已到期、被撤銷，或閒置太久。需要時請從平台後台重新進入";

export const AUTH_API = {
  health: "/api/health",
  me: "/api/v1/auth/me",
  login: "/api/v1/auth/login",
  logout: "/api/v1/auth/logout",
  logoutAll: "/api/v1/auth/logout-all",
  register: "/api/v1/auth/register",
  verify: "/api/v1/auth/verify",
  forgot: "/api/v1/auth/password/forgot",
  reset: "/api/v1/auth/password/reset",
  change: "/api/v1/auth/password/change",
  totpSetup: "/api/v1/auth/totp/setup",
  totpEnable: "/api/v1/auth/totp/enable",
  totpDisable: "/api/v1/auth/totp/disable",
  companySwitch: "/api/v1/company/switch",
  inviteAccept: "/api/v1/company/invitations/accept",
  inviteSignup: "/api/v1/company/invitations/signup",
  firmInviteAccept: "/api/v1/firm/invitations/accept",
  supportStart: "/api/v1/support/session/start",
  supportSession: "/api/v1/support/session",
  supportEnd: "/api/v1/support/session/end",
  // SP6 Task 23：條款、我的邀請
  legal: "/api/v1/legal",
  legalAccept: "/api/v1/legal/accept",
  invitations: "/api/v1/auth/invitations",
  invitationAccept: (kind: string, id: string) => `/api/v1/auth/invitations/${encodeURIComponent(kind)}/${encodeURIComponent(id)}/accept`,
} as const;

export interface LoginInput {
  email: string;
  password: string;
  /** 兩步驟驗證碼或備用碼；後端回 `totp_required` 之後才需要。 */
  totp?: string;
}

/** `POST /company/switch`、`/company`、`/invitations/accept` 的回應都帶新的 csrf。 */
interface CsrfRotated {
  csrf: string;
  active_company_id?: string;
  company?: { id: string };
}

/**
 * 模式與帳號狀態。
 * - 模式由 `/api/health` 決定：沒有 `mode` 欄位（或讀取失敗）視為模擬模式，所有畫面照舊。
 * - 正式模式：帳號、可進入的公司與事務所、目前公司；csrf 與 `X-Company-Id` 交給 api client。
 */
export const useAuthStore = defineStore("auth", () => {
  const mode = ref<AppMode>("simulation");
  const deployment = ref<Deployment | null>(null);
  const account = ref<AuthAccount | null>(null);
  const companies = ref<CompanySummary[]>([]);
  const firms = ref<FirmSummary[]>([]);
  const activeCompanyId = ref<string | null>(null);
  /** 已向後端確認過登入狀態（`/auth/me`）。 */
  const checked = ref(false);
  /** 確認登入狀態失敗（不是 401）：App 顯示說明與「重新讀取」。 */
  const checkError = ref("");
  /** 因 401 `auth_required` 被登出（工作階段過期或被作廢），登入頁顯示說明。 */
  const sessionExpired = ref(false);
  /** 平台支援人員的檢視（`/support/session`）；不在支援模式時為 null。 */
  const support = ref<SupportSessionInfo | null>(null);
  /** 支援檢視因授權到期、撤銷或閒置而結束（支援頁顯示說明）。 */
  const supportEnded = ref(false);
  /** 待同意的條款（雲端正式模式的 `pending_legal`）；沒有時是空陣列。 */
  const pendingLegal = ref<PendingLegal[]>([]);
  /** 使用者按了「先去匯出資料」：這個分頁先不顯示同意畫面（重新整理或重新登入後再顯示）。 */
  const legalDeferred = ref(false);

  const isProduction = computed(() => mode.value === "production");
  const isAuthenticated = computed(() => account.value !== null);
  /** 支援模式：唯讀檢視一家公司，沒有帳號；所有寫入按鈕停用（writeGuard）。 */
  const isSupport = computed(() => support.value !== null);
  /** 自架版不開放註冊（後端 404）；不知道部署方式時也不顯示。 */
  const canRegister = computed(() => isProduction.value && deployment.value === "cloud");
  const activeCompany = computed(() => companies.value.find((c) => c.id === activeCompanyId.value) ?? null);
  /** 雲端版才有記帳事務所。 */
  const isCloud = computed(() => isProduction.value && deployment.value === "cloud");
  /** 有待同意的條款而且還沒按「先去匯出資料」：主畫面先顯示同意畫面（LegalAcceptGate）。 */
  const legalBlocking = computed(() => isProduction.value && !isSupport.value && pendingLegal.value.length > 0 && !legalDeferred.value);
  /** 目前公司不是自己的公司：以記帳士身分進入事務所的客戶公司。 */
  const inClientCompany = computed(() => !isSupport.value && activeCompanyId.value !== null && activeCompany.value === null);

  // api client 的模式、帳號與公司是模組層級的狀態；store 建立時與預設值同步
  setMode(mode.value);
  setCompanyId(null);
  setAccountId(null);
  setSessionId(null);

  let healthLoad: Promise<void> | null = null;
  let meLoad: Promise<SessionPayload | null> | null = null;

  function setModeValue(next: AppMode): void {
    mode.value = next;
    setMode(next);
  }

  function setActiveCompany(id: string | null): void {
    activeCompanyId.value = id;
    setCompanyId(id);
  }

  /** 讀取 `/api/health` 決定模式（只讀一次）。讀取失敗時維持模擬模式，與舊版前端相同。 */
  function loadHealth(): Promise<void> {
    healthLoad ??= (async () => {
      try {
        const h = await get<HealthResponse>(AUTH_API.health);
        if (h?.mode === "production") {
          deployment.value = h.deployment === "self_hosted" || h.deployment === "cloud" ? h.deployment : null;
          setModeValue("production");
        }
      } catch (err) {
        // 讀不到健康檢查：這次維持模擬模式。正式後端之後的請求會回 401 auth_required，由 expire() 改為正式模式。
        // 暫時性的失敗（網路、5xx、429）不記住結果，下次換頁時再讀一次；404 代表沒有這個端點，視為模擬模式。
        const status = err instanceof ApiError ? err.status : 0;
        if (status === 0 || status === 429 || status >= 500) healthLoad = null;
      }
    })();
    return healthLoad;
  }

  /**
   * 路由守衛等待這裡：先決定模式，正式模式再確認登入狀態（只確認一次）。
   * 確認失敗但不是 401 時記在 `checkError`，不當成未登入。
   */
  async function ready(): Promise<void> {
    await loadHealth();
    if (!isProduction.value || checked.value || checkError.value) return;
    try {
      // 這個分頁在支援模式：以 `/support/session` 取代 `/auth/me`；支援已結束時改回一般的登入狀態
      if (readSupport() && (await loadSupport())) return;
      await me();
    } catch {
      checkError.value = CHECK_FAILED;
    }
  }

  /** 結束支援模式的前端狀態（不呼叫後端）。 */
  function dropSupport(): void {
    const was = support.value !== null || readSupport() !== null;
    clearSupport();
    setSupportGrant(null);
    support.value = null;
    if (was) {
      setActiveCompany(null);
      resetData();
    }
  }

  /**
   * 讀取支援身分（`GET /support/session`，帶 `X-Support-Grant` 與 `X-Company-Id`）。
   * 成功回傳 true；授權已到期、撤銷或閒置（404／401）時清掉支援狀態並記下 `supportEnded`，回傳 false；
   * 其他錯誤照樣丟出（由 ready 顯示「無法確認登入狀態」）。
   */
  async function loadSupport(): Promise<boolean> {
    const saved = readSupport();
    if (!saved) return false;
    setSupportGrant(saved.grant_id);
    setCompanyId(saved.company_id);
    try {
      const info = await get<SupportSessionInfo>(AUTH_API.supportSession);
      support.value = info;
      setActiveCompany(info.company_id);
      supportEnded.value = false;
      checked.value = true;
      return true;
    } catch (err) {
      if (err instanceof ApiError && (err.status === 404 || err.status === 401)) {
        dropSupport();
        supportEnded.value = true;
        return false;
      }
      setSupportGrant(null);
      setCompanyId(activeCompanyId.value);
      throw err;
    }
  }

  /** 兌換支援入口權杖（使用者已確認），之後這個分頁以支援身分唯讀檢視那家公司。 */
  async function startSupport(token: string): Promise<void> {
    const started = await accountPost<SupportSessionStarted>(AUTH_API.supportStart, { token });
    // 原本登入的帳號資料不再使用（後端以 X-Support-Grant 決定身分）
    account.value = null;
    setAccountId(null);
    setSessionId(null);
    companies.value = [];
    firms.value = [];
    setCsrf("");
    resetData();
    saveSupport({ grant_id: String(started.grant_id), company_id: started.company_id });
    if (!(await loadSupport())) throw new ApiError(404, "support_grant_missing", SUPPORT_ENDED);
  }

  /** 結束支援檢視：後端刪除支援工作階段並清除 cookie；失敗也照樣離開支援模式。 */
  async function endSupport(): Promise<void> {
    try {
      await accountPost(AUTH_API.supportEnd);
    } catch {
      // cookie 會自然到期；前端照樣離開
    }
    dropSupport();
    checked.value = false;
  }

  /** 支援讀取回 404 `support_grant_missing`：授權已失效，離開支援模式並說明。 */
  function supportExpired(): void {
    if (!isSupport.value) return;
    dropSupport();
    supportEnded.value = true;
    checked.value = false;
  }

  /** 「重新讀取」：清掉上次的失敗，再確認一次。 */
  async function retryCheck(): Promise<void> {
    checkError.value = "";
    await ready();
  }

  /**
   * 換帳號、登出、工作階段失效或換公司：丟掉上一份公司資料與引導狀態；未確認的寫入不再重送
   * （收據屬於原本的工作階段與公司），有丟掉時提示使用者先檢查資料。
   */
  function resetData(): void {
    const dropped = dropPending();
    useWorkspaceStore().reset({ droppedPending: dropped });
    useGuideStore().reset();
  }

  /** 套用登入（或 me、以邀請建立帳號）的回應：帳號、公司、csrf 與目前公司。 */
  function applySession(payload: SessionPayload): void {
    const prevAccount = account.value?.id ?? null;
    const prevCompany = activeCompanyId.value;
    account.value = payload.account;
    setAccountId(payload.account?.id ?? null);
    setSessionId(typeof payload.session_id === "string" ? payload.session_id : null);
    companies.value = Array.isArray(payload.companies) ? payload.companies : [];
    firms.value = Array.isArray(payload.firms) ? payload.firms : [];
    pendingLegal.value = Array.isArray(payload.pending_legal) ? payload.pending_legal : [];
    checked.value = true;
    sessionExpired.value = false;
    setCsrf(payload.csrf);
    // 後端記住的「上次停在哪家公司」不在清單中（例如已被移除）時，改用第一家。
    // 事務所的客戶公司不列在 companies：有事務所的帳號保留後端記住的公司（存取權由後端每次檢查，
    // 失去委任時請求回 company_missing，由路由回到客戶清單）。
    const remembered = payload.active_company_id;
    const lost = remembered !== null && safeSession.get(LOST_KEY) === lostMarker(payload.account?.id, remembered);
    const known =
      companies.value.some((c) => c.id === remembered) || (remembered !== null && firms.value.length > 0 && !lost);
    setActiveCompany(known ? remembered : (companies.value[0]?.id ?? null));
    const accountChanged = prevAccount !== null && prevAccount !== payload.account?.id;
    const companyChanged = prevCompany !== null && prevCompany !== activeCompanyId.value;
    if (accountChanged || companyChanged) resetData();
  }

  function clear(): void {
    safeSession.remove(LOST_KEY);
    account.value = null;
    setAccountId(null);
    setSessionId(null);
    companies.value = [];
    firms.value = [];
    pendingLegal.value = [];
    legalDeferred.value = false;
    setActiveCompany(null);
    setCsrf("");
    resetData();
  }

  /** 確認登入狀態；未登入（401）時清除帳號並回傳 null，其他錯誤照樣丟出。 */
  function me(): Promise<SessionPayload | null> {
    meLoad ??= (async () => {
      try {
        const payload = await get<SessionPayload>(AUTH_API.me);
        applySession(payload);
        return payload;
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          clear();
          checked.value = true;
          return null;
        }
        throw err;
      } finally {
        meLoad = null;
      }
    })();
    return meLoad;
  }

  async function login(input: LoginInput): Promise<SessionPayload> {
    const body: Record<string, string> = { email: input.email, password: input.password };
    if (input.totp) body.totp = input.totp;
    const payload = await accountPost<SessionPayload>(AUTH_API.login, body);
    // 每次登入都是新的工作階段：上一個工作階段的資料與未確認的寫入一律丟掉
    resetData();
    applySession(payload);
    return payload;
  }

  /** 登出這個瀏覽器；工作階段已失效（401）也視為完成。 */
  async function logout(): Promise<void> {
    try {
      await accountPost(AUTH_API.logout);
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 401)) throw err;
    }
    clear();
    checked.value = true;
  }

  /** 作廢其他所有裝置的登入，再登出這個瀏覽器。 */
  async function logoutAll(): Promise<void> {
    await accountPost(AUTH_API.logoutAll);
    await logout();
  }

  /** 套用輪換後的 csrf，並把回應中的公司設為目前公司。 */
  function applyRotation(res: CsrfRotated, companyId: string | null = null): void {
    setCsrf(res.csrf);
    const id = res.active_company_id ?? res.company?.id ?? companyId;
    if (id && id !== activeCompanyId.value) {
      setActiveCompany(id);
      resetData();
    }
  }

  /**
   * 切換公司：後端記住這家公司並輪換 csrf。之後的請求都帶新的 `X-Company-Id`；
   * 畫面資料由呼叫端重新讀取（workspace store 的 refresh）。
   */
  async function switchCompany(id: string): Promise<void> {
    const res = await accountPost<CsrfRotated>(AUTH_API.companySwitch, { company_id: id });
    // 後端已改記新的公司，先前記下的失效公司不再需要
    safeSession.remove(LOST_KEY);
    applyRotation(res, id);
  }

  /**
   * 離開目前公司（例如記帳士失去客戶的委任）：之後的請求不帶公司，資料一併丟掉。
   * `lost`：記下這家公司，重新整理時不再自動進入（後端仍記著它，直到切換到別家公司）。
   */
  function leaveCompany(lost = false): void {
    if (activeCompanyId.value === null) return;
    const marker = lostMarker(account.value?.id, activeCompanyId.value);
    if (lost && marker) safeSession.set(LOST_KEY, marker);
    setActiveCompany(null);
    resetData();
  }

  /**
   * 已登入時接受邀請；成功後以這家公司為目前公司，再重新讀取公司清單。
   * 重新讀取失敗時（邀請已經接受了）先把這家公司加進清單，讓使用者仍能進入。
   */
  async function acceptInvitation(token: string): Promise<void> {
    const res = await accountPost<CsrfRotated & { company: CompanySummary; roles?: string[] }>(AUTH_API.inviteAccept, { token });
    if (res.company && !companies.value.some((c) => c.id === res.company.id)) {
      companies.value = [...companies.value, { id: res.company.id, name: res.company.name, tax_id: res.company.tax_id ?? null, roles: res.roles ?? [] }];
    }
    applyRotation(res);
    try {
      const payload = await get<SessionPayload>(AUTH_API.me);
      applySession({ ...payload, active_company_id: res.company?.id ?? payload.active_company_id });
    } catch {
      // 清單稍後（下次 me）再更新；邀請已接受，csrf 與公司已套用
    }
  }


  /** 還沒有帳號：以邀請連結設定密碼與名稱，成功後直接登入。 */
  async function signupWithInvitation(token: string, password: string, displayName: string): Promise<void> {
    const payload = await accountPost<SessionPayload>(AUTH_API.inviteSignup, {
      token,
      password,
      display_name: displayName,
    });
    resetData();
    applySession(payload);
  }

  /**
   * 同意一份待同意的條款（命令 `legal.accept`，帳號層級；唯讀期間照樣可以同意）。
   * 回應是更新後的 `pending_legal`；版本已經換新（409）時由呼叫端顯示訊息並重新讀取。
   */
  async function acceptLegal(item: PendingLegal): Promise<void> {
    const body: Record<string, unknown> = { kind: item.kind, version: item.version };
    if (item.company_id) body.company_id = item.company_id;
    const res = await accountPost<{ pending_legal: PendingLegal[] }>(AUTH_API.legalAccept, body);
    pendingLegal.value = Array.isArray(res?.pending_legal) ? res.pending_legal : [];
    if (pendingLegal.value.length === 0) legalDeferred.value = false;
  }

  /** 「先去匯出資料」：這個分頁先不擋，可以查詢與匯出；之後可以從提示列回到同意畫面。 */
  function deferLegal(defer = true): void {
    legalDeferred.value = defer;
  }

  /**
   * 接受「我的邀請」裡的一筆（`POST /auth/invitations/{kind}/{id}/accept`）。公司的邀請：以這家公司為
   * 目前公司（新的 csrf），再重新讀取公司清單；事務所的邀請：重新讀取後回傳事務所 id。
   */
  async function acceptInboxInvitation(kind: string, id: string): Promise<{ companyId: string | null; firmId: string | null }> {
    const res = await accountPost<Partial<CsrfRotated> & { company?: CompanySummary; roles?: string[]; firm?: { id: string } }>(
      AUTH_API.invitationAccept(kind, id),
    );
    if (res.company) {
      const joined = res.company;
      if (!companies.value.some((c) => c.id === joined.id)) {
        companies.value = [...companies.value, { id: joined.id, name: joined.name, tax_id: joined.tax_id ?? null, roles: res.roles ?? [] }];
      }
      if (res.csrf) applyRotation({ csrf: res.csrf, company: { id: joined.id } });
    }
    try {
      const payload = await get<SessionPayload>(AUTH_API.me);
      applySession({ ...payload, active_company_id: res.company?.id ?? payload.active_company_id });
    } catch {
      // 清單稍後（下次 me）再更新；邀請已接受
    }
    return { companyId: res.company?.id ?? null, firmId: res.firm?.id ?? null };
  }

  /**
   * 收到 401 `auth_required`：清除帳號，登入頁顯示「登入已失效」。
   * 健康檢查讀不到而暫時當成模擬模式時，這個回應代表後端其實是正式模式。
   */
  function expire(): void {
    if (!isProduction.value) setModeValue("production");
    if (account.value !== null) sessionExpired.value = true;
    clear();
    checked.value = true;
  }

  function updateAccount(patch: Partial<AuthAccount>): void {
    if (account.value) account.value = { ...account.value, ...patch };
  }

  /** 修改自己的顯示名稱（`PATCH /auth/me`）；回應與 me 相同，只取帳號資料。 */
  async function updateDisplayName(displayName: string): Promise<void> {
    const payload = await accountWrite<SessionPayload>("PATCH", AUTH_API.me, { display_name: displayName });
    if (payload?.account) updateAccount({ display_name: payload.account.display_name });
  }

  return {
    mode,
    deployment,
    account,
    companies,
    firms,
    activeCompanyId,
    checked,
    checkError,
    sessionExpired,
    support,
    supportEnded,
    pendingLegal,
    legalDeferred,
    legalBlocking,
    acceptLegal,
    deferLegal,
    acceptInboxInvitation,
    isSupport,
    isProduction,
    isAuthenticated,
    canRegister,
    activeCompany,
    isCloud,
    inClientCompany,
    leaveCompany,
    loadHealth,
    ready,
    retryCheck,
    resetData,
    applySession,
    me,
    login,
    logout,
    logoutAll,
    switchCompany,
    acceptInvitation,
    signupWithInvitation,
    applyRotation,
    expire,
    clear,
    updateAccount,
    updateDisplayName,
    loadSupport,
    startSupport,
    endSupport,
    supportExpired,
  };
});
