import { PROD_HEALTH, session } from "./authHarness";
import { C1, roleView } from "./prodHarness";

/** 啟用電子發票模組的公司（電子發票依賴銷售）。 */
export const EINV_MODULES = ["crm", "inventory", "purchasing", "sales", "einvoice"];
/** 電子發票模組的權限（後端 permissions 表，SP4 Task 2）；測試只用來組 view。 */
export const EINV_PERMS = ["einvoice:read", "einvoice:issue", "einvoice:void", "einvoice:manage", "einvoice:register_external"];

/** `/erp/options` 的載具類別（SP4 Task 13：`{value, label, pattern, verify}`）。 */
export const CARRIER_TYPES = [
  { value: "3J0002", label: "手機條碼（後端）", pattern: "^/[0-9A-Z.+-]{7}$", verify: "mobile_barcode" },
  { value: "CQ0001", label: "自然人憑證（後端）", pattern: "^[A-Z]{2}[0-9]{14}$", verify: null },
  { value: "vendor", label: "會員載具（後端）", pattern: null, verify: null },
];

/** `/erp/options` 的其他電子發票選項（SP4 Task 13，`{value, label}`）。 */
export const EINV_OPTIONS = {
  einvoice_carrier_types: CARRIER_TYPES,
  einvoice_external_kinds: [
    { value: "e_invoice", label: "電子發票（後端）" },
    { value: "triplicate", label: "三聯式手開（後端）" },
    { value: "cash_register_duplicate", label: "二聯式收銀機（後端）" },
  ],
  einvoice_default_carrier_policies: [
    { value: "vendor_member_carrier", label: "存入加值中心會員載具（後端）" },
    { value: "print", label: "列印紙本證明聯（後端）" },
  ],
  einvoice_zero_tax_reasons: [
    { value: "71", label: "外銷貨物（後端）" },
    { value: "72", label: "與外銷有關之勞務（後端）" },
  ],
  einvoice_customs_marks: [
    { value: "1", label: "非經海關出口（後端）" },
    { value: "2", label: "經海關出口（後端）" },
  ],
};

export function einvView(perms: string[] = EINV_PERMS) {
  const view = roleView("owner", C1, "csrf-view", EINV_MODULES);
  return { ...view, permissions: [...view.permissions, ...perms] };
}

export function einvBase(over: Record<string, unknown> = {}, perms: string[] = EINV_PERMS) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": einvView(perms),
    "/api/v1/erp/options": { tax_types: [{ value: "taxable", label: "應稅（後端）" }, { value: "zero_rated", label: "零稅率（後端）" }, { value: "exempt", label: "免稅（後端）" }], ...EINV_OPTIONS },
    ...over,
  };
}
