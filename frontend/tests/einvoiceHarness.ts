import { PROD_HEALTH, session } from "./authHarness";
import { C1, roleView } from "./prodHarness";

/** 啟用電子發票模組的公司（電子發票依賴銷售）。 */
export const EINV_MODULES = ["crm", "inventory", "purchasing", "sales", "einvoice"];
/** 電子發票模組的權限（後端 permissions 表，SP4 Task 2）；測試只用來組 view。 */
export const EINV_PERMS = ["einvoice:read", "einvoice:issue", "einvoice:void", "einvoice:manage", "einvoice:register_external"];

/** `/erp/options` 的載具類別（SP4 Task 13 的契約，`{value, label}`）。 */
export const CARRIER_TYPES = [
  { value: "3J0002", label: "手機條碼（後端）" },
  { value: "CQ0001", label: "自然人憑證（後端）" },
  { value: "vendor", label: "會員載具（後端）" },
];

export function einvView(perms: string[] = EINV_PERMS) {
  const view = roleView("owner", C1, "csrf-view", EINV_MODULES);
  return { ...view, permissions: [...view.permissions, ...perms] };
}

export function einvBase(over: Record<string, unknown> = {}, perms: string[] = EINV_PERMS) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": einvView(perms),
    "/api/v1/erp/options": { tax_types: [{ value: "taxable", label: "應稅（後端）" }, { value: "zero_rated", label: "零稅率（後端）" }, { value: "exempt", label: "免稅（後端）" }], einvoice_carrier_types: CARRIER_TYPES },
    ...over,
  };
}
