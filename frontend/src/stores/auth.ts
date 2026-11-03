import { defineStore } from "pinia";
import { computed, ref } from "vue";
import { accountPost, ApiError, get, setCompanyId, setCsrf, setMode } from "../api/client";
import type { AppMode, AuthAccount, CompanySummary, Deployment, HealthResponse, SessionPayload } from "../api/types";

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
  const firms = ref<Record<string, unknown>[]>([]);
  const activeCompanyId = ref<string | null>(null);
  /** 已向後端確認過登入狀態（`/auth/me`）。 */
  const checked = ref(false);
  /** 因 401 `auth_required` 被登出（工作階段過期或被作廢），登入頁顯示說明。 */
  const sessionExpired = ref(false);

  const isProduction = computed(() => mode.value === "production");
  const isAuthenticated = computed(() => account.value !== null);
  /** 自架版不開放註冊（後端 404）；不知道部署方式時也不顯示。 */
  const canRegister = computed(() => isProduction.value && deployment.value === "cloud");
  const activeCompany = computed(() => companies.value.find((c) => c.id === activeCompanyId.value) ?? null);

  // api client 的模式與公司是模組層級的狀態；store 建立時與預設值同步
  setMode(mode.value);
  setCompanyId(null);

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
      } catch {
        // 讀不到健康檢查：維持模擬模式。正式後端之後的請求會回 401 auth_required，由 expire() 改為正式模式。
      }
    })();
    return healthLoad;
  }

  /** 路由守衛等待這裡：先決定模式，正式模式再確認登入狀態（只確認一次）。 */
  async function ready(): Promise<void> {
    await loadHealth();
    if (isProduction.value && !checked.value) await me();
  }

  /** 套用登入（或 me、以邀請建立帳號）的回應：帳號、公司、csrf 與目前公司。 */
  function applySession(payload: SessionPayload): void {
    account.value = payload.account;
    companies.value = Array.isArray(payload.companies) ? payload.companies : [];
    firms.value = Array.isArray(payload.firms) ? payload.firms : [];
    checked.value = true;
    sessionExpired.value = false;
    setCsrf(payload.csrf);
    // 後端記住的「上次停在哪家公司」不在清單中（例如已被移除）時，改用第一家
    const remembered = payload.active_company_id;
    const known = companies.value.some((c) => c.id === remembered);
    setActiveCompany(known ? remembered : (companies.value[0]?.id ?? null));
  }

  function clear(): void {
    account.value = null;
    companies.value = [];
    firms.value = [];
    setActiveCompany(null);
    setCsrf("");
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
    if (id) setActiveCompany(id);
  }

  /**
   * 切換公司：後端記住這家公司並輪換 csrf。之後的請求都帶新的 `X-Company-Id`；
   * 畫面資料由呼叫端重新讀取（workspace store 的 refresh）。
   */
  async function switchCompany(id: string): Promise<void> {
    const res = await accountPost<CsrfRotated>(AUTH_API.companySwitch, { company_id: id });
    applyRotation(res, id);
  }

  /** 已登入時接受邀請；成功後重新讀取公司清單，並以這家公司為目前公司。 */
  async function acceptInvitation(token: string): Promise<void> {
    const res = await accountPost<CsrfRotated>(AUTH_API.inviteAccept, { token });
    const payload = await get<SessionPayload>(AUTH_API.me);
    applySession(payload);
    applyRotation({ ...res, csrf: payload.csrf });
  }

  /** 還沒有帳號：以邀請連結設定密碼與名稱，成功後直接登入。 */
  async function signupWithInvitation(token: string, password: string, displayName: string): Promise<void> {
    const payload = await accountPost<SessionPayload>(AUTH_API.inviteSignup, {
      token,
      password,
      display_name: displayName,
    });
    applySession(payload);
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

  return {
    mode,
    deployment,
    account,
    companies,
    firms,
    activeCompanyId,
    checked,
    sessionExpired,
    isProduction,
    isAuthenticated,
    canRegister,
    activeCompany,
    loadHealth,
    ready,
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
  };
});
