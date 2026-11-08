/**
 * 傳票頁預設的檢視：記帳士與會計習慣看借貸分錄，其他人先看「錢的流向」。
 * 這是計畫指定的介面規則（不是權限或名稱的對照表）；角色鍵與選單「會計」分組預設展開的角色相同。
 */
export type VoucherView = "flow" | "entries";

const ENTRIES_ROLES = ["bookkeeper", "accountant"];

export function useVoucherView(roles: readonly string[]): VoucherView {
  return roles.some((r) => ENTRIES_ROLES.includes(r)) ? "entries" : "flow";
}
