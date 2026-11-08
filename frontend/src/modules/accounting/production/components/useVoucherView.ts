/**
 * 傳票頁預設的檢視：後端的 `nav_open_groups` 含「accounting」的人（記帳士、會計）預設看借貸分錄，
 * 其他人先看「錢的流向」。哪些角色屬於會計由後端決定，前端不存角色鍵。
 */
export type VoucherView = "flow" | "entries";

export function useVoucherView(navOpenGroups: readonly string[] | null | undefined): VoucherView {
  return (navOpenGroups ?? []).includes("accounting") ? "entries" : "flow";
}
