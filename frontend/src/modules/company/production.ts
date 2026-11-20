import { computed } from "vue";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import { routeOpen } from "../shared/production/routes";

/** 正式模式公司、成員、委任與稽核的 API 路徑。 */
export const COMPANY_API = {
  company: "/api/v1/company",
  modules: "/api/v1/company/modules",
  enableModule: "/api/v1/company/modules/enable",
  members: "/api/v1/company/members",
  invite: "/api/v1/company/members/invite",
  invitations: "/api/v1/company/invitations",
  engagements: "/api/v1/company/engagements",
  audit: "/api/v1/company/audit",
  templates: "/api/templates",
  taxIdClaims: "/api/v1/company/tax-id-claims",
} as const;

/** 成員邀請信因對方信箱這一小時的額度延後寄出（回應的 `mail_deferred`）時的說明。 */
export const INVITE_MAIL_DEFERRED = "邀請已建立，但對方信箱這一小時收到太多邀請信，信件會稍後寄出；對方登入後也可以在『我的邀請』直接接受";
/** 委任邀請信延後寄出時的說明（委任邀請不在「我的邀請」，對方收到信後處理）。 */
export const ENGAGEMENT_MAIL_DEFERRED = "委任邀請已建立，但對方信箱這一小時收到太多邀請信，信件會稍後寄出";

export const FIRM_API = {
  root: "/api/v1/firm",
  firm: (id: string) => `/api/v1/firm/${encodeURIComponent(id)}`,
} as const;

/**
 * 角色的白話名稱：一律用後端給的 `role_labels`（與 `roles` 同順序）；舊回應沒有時照原樣顯示代碼。
 * 前端不另存角色名稱或「哪些角色可以指派」的對照表（Ruling T13-roles）。
 */
export function rolesText(holder: { roles: readonly string[]; role_labels?: readonly string[] } | null | undefined): string {
  if (!holder) return "";
  return holder.roles.map((r, i) => holder.role_labels?.[i] ?? r).join("、");
}

/** 目前公司的權限（正式模式 view 的 `permissions`）。 */
export function usePermissions() {
  const store = useWorkspaceStore();
  const perms = computed(() => new Set(store.companyView?.permissions ?? []));
  return {
    perms,
    can: (permission: string) => perms.value.has(permission),
    /** 能不能打開這一頁（模組與權限，與路由守衛同一個判斷）。 */
    canOpen: (routeName: string) => routeOpen(routeName, store.companyView),
    /** 公司有沒有啟用這個模組。 */
    hasModule: (module: string) => (store.companyView?.modules ?? []).includes(module),
  };
}

/**
 * 正式模式的首頁：在客戶公司裡（記帳士身分）或還沒進入任何公司時，是事務所的客戶清單；
 * 在自己的公司裡是那家公司的首頁（同時有事務所的帳號也一樣）。
 */
export function homePath(): string {
  const auth = useAuthStore();
  const firm = auth.firms[0];
  if (firm && (auth.activeCompanyId === null || auth.inClientCompany)) return `/firm/${firm.id}`;
  return "/overview";
}
