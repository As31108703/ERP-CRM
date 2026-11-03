import { computed } from "vue";
import type { Deployment } from "../../api/types";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";

/** 正式模式公司、成員、委任與稽核的 API 路徑。 */
export const COMPANY_API = {
  company: "/api/v1/company",
  members: "/api/v1/company/members",
  invite: "/api/v1/company/members/invite",
  invitations: "/api/v1/company/invitations",
  engagements: "/api/v1/company/engagements",
  audit: "/api/v1/company/audit",
  templates: "/api/templates",
} as const;

export const FIRM_API = {
  root: "/api/v1/firm",
  firm: (id: string) => `/api/v1/firm/${encodeURIComponent(id)}`,
} as const;

/** 角色的白話名稱（介面文字）。 */
export const ROLE_LABELS: Record<string, string> = {
  owner: "老闆",
  accountant: "會計",
  sales: "業務",
  warehouse: "倉管",
  bookkeeper: "記帳士",
  firm_owner: "事務所負責人",
  firm_staff: "事務所同仁",
};

/** 每個角色能做什麼（給邀請與調整角色時參考的一句話）。 */
export const ROLE_HINTS: Record<string, string> = {
  owner: "什麼都能做，包括管理成員",
  accountant: "看帳、管客戶，也能處理記帳事務所委任",
  sales: "管理客戶與聯絡人",
  warehouse: "查看客戶資料",
  bookkeeper: "查看資料與操作紀錄",
};

/** 公司內可以直接指派的角色：雲端版的記帳士只能經由事務所委任取得，自架版可直接指派。 */
export function assignableRoles(deployment: Deployment | null): string[] {
  const base = ["owner", "accountant", "sales", "warehouse"];
  return deployment === "self_hosted" ? [...base, "bookkeeper"] : base;
}

export function roleLabel(role: string): string {
  return ROLE_LABELS[role] ?? role;
}

export function rolesText(roles: readonly string[]): string {
  return roles.map(roleLabel).join("、");
}

/** 目前公司的權限（正式模式 view 的 `permissions`）。 */
export function usePermissions() {
  const store = useWorkspaceStore();
  const perms = computed(() => new Set(store.companyView?.permissions ?? []));
  return { perms, can: (permission: string) => perms.value.has(permission) };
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
