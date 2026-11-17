import { C1, C2 } from "./authHarness";
// 先載入正式模式的延遲載入頁，路由切換時不必等模組轉譯
import "../src/modules/company/CreateCompanyPage.vue";
import "../src/modules/company/MembersPage.vue";
import "../src/modules/company/CompanyProfilePage.vue";
import "../src/modules/company/EngagementsPage.vue";
import "../src/modules/company/AuditPage.vue";
import "../src/modules/company/ProductionHomePage.vue";
import "../src/modules/firm/CreateFirmPage.vue";
import "../src/modules/firm/FirmMembersPage.vue";
import "../src/modules/firm/ClientsHomePage.vue";
import "../src/modules/firm/FirmEngagementsPage.vue";
import "../src/modules/firm/AcceptFirmInvitePage.vue";
import "../src/modules/crm/CrmProductionPage.vue";
import "../src/modules/inventory/production/ItemsPage.vue";
import "../src/modules/inventory/production/WarehousesPage.vue";
import "../src/modules/purchasing/production/SuppliersPage.vue";
import "../src/modules/sales/production/ChannelAccountsPage.vue";
import "../src/modules/inventory/production/StockPage.vue";
import "../src/modules/inventory/production/OpeningPage.vue";
import "../src/modules/inventory/production/TransferPage.vue";
import "../src/modules/inventory/production/AdjustPage.vue";
import "../src/modules/inventory/production/CountPage.vue";
import "../src/modules/inventory/production/LotTracePage.vue";
import "../src/modules/purchasing/production/PurchaseOrderPage.vue";
import "../src/modules/purchasing/production/ReceiptPage.vue";
import "../src/modules/purchasing/production/PurchaseReturnPage.vue";
import "../src/modules/purchasing/production/ReplenishPage.vue";
import "../src/modules/sales/production/QuotePage.vue";
import "../src/modules/sales/production/QuotePrint.vue";
import "../src/modules/sales/production/SalesOrderPage.vue";
import "../src/modules/sales/production/ShipmentPage.vue";
import "../src/modules/sales/production/SalesReturnPage.vue";
import "../src/modules/retail/production/MembersPage.vue";
import "../src/modules/retail/production/PriceRulesPage.vue";
import "../src/modules/retail/production/StoreSaleImportPage.vue";
import "../src/modules/retail/production/StoreSalesPage.vue";
import "../src/modules/costing/production/CostClosePage.vue";
import "../src/modules/costing/production/InventoryLedgerPage.vue";
import "../src/modules/costing/production/LedgerPrint.vue";
import "../src/modules/company/EventsPage.vue";
import "../src/modules/manufacturing/production/BomListPage.vue";
import "../src/modules/manufacturing/production/BomPage.vue";
import "../src/modules/manufacturing/production/BomExplodePage.vue";
import "../src/modules/manufacturing/production/WorkOrderPage.vue";
import "../src/modules/manufacturing/production/IssuePage.vue";
import "../src/modules/manufacturing/production/MaterialReturnPage.vue";
import "../src/modules/manufacturing/production/FgReceiptPage.vue";
import "../src/modules/manufacturing/production/MrpPage.vue";
import "../src/modules/manufacturing/production/WipLedgerPage.vue";
import "../src/modules/manufacturing/production/WipLedgerPrint.vue";
import "../src/modules/manufacturing/production/DailyReportPage.vue";
import "../src/modules/manufacturing/production/DailyReportPrint.vue";
import "../src/modules/accounting/production/AccountsPage.vue";
import "../src/modules/accounting/production/BankAccountsPage.vue";
import "../src/modules/accounting/production/AccountingSettingsPage.vue";
import "../src/modules/accounting/production/VouchersPage.vue";
import "../src/modules/accounting/production/VoucherPage.vue";
import "../src/modules/accounting/production/PostingPendingPage.vue";
import "../src/modules/accounting/production/OpeningWizardPage.vue";

export { C1, C2 };
export const F1 = "33333333-3333-4333-8333-333333333333";
export const ME = "a1";

/** 各角色的權限（與後端 §5.5 的表相同，只供測試組出 view）。 */
const ERP_ALL = ["inventory:read", "purchasing:read", "sales:read", "retail:read"];
/** 會計模組的 12 個權限（後端 permissions._TABLE，SP3 Task 1）。 */
const ACC_BOOKS = ["accounting:read", "accounting:write", "accounting:review", "accounting:settings", "accounting:close", "recon:write", "vat:read", "vat:prepare"];
const ACC_ALL = [...ACC_BOOKS, "accounting:reopen", "arap:read", "arap:write", "expense:write"];
const ACC_ACCOUNTANT = ACC_ALL.filter((p) => p !== "accounting:reopen");
const PERMS: Record<string, string[]> = {
  owner: ["audit:read", "company:manage", "company:manage_engagements", "company:manage_members", "company:read", "crm:read", "crm:write", "guide:write", ...ERP_ALL, "inventory:write", "inventory:manage", "purchasing:write", "sales:write", "sales:ship", "retail:write", "manufacturing:read", "manufacturing:write", "cost:read", "cost:close", ...ACC_ALL],
  accountant: ["audit:read", "company:manage_engagements", "company:read", "crm:read", "crm:write", "guide:write", ...ERP_ALL, "inventory:manage", "purchasing:write", "sales:write", "retail:write", "manufacturing:read", "cost:read", "cost:close", ...ACC_ACCOUNTANT],
  sales: ["company:read", "crm:read", "crm:write", "guide:write", ...ERP_ALL.filter((p) => p !== "purchasing:read"), "sales:write", "sales:ship", "retail:write", "arap:read", "expense:write"],
  warehouse: ["company:read", "crm:read", "guide:write", ...ERP_ALL, "inventory:write", "purchasing:write", "sales:ship", "manufacturing:read", "manufacturing:write", "expense:write"],
  bookkeeper: ["audit:read", "company:read", "crm:read", ...ERP_ALL, "manufacturing:read", "cost:read", "cost:close", ...ACC_ALL],
};

/** 啟用製造模組的公司（製造依賴庫存與採購）。 */
export const MFG_MODULES = ["crm", "inventory", "purchasing", "sales", "manufacturing"];

/** 啟用會計模組的零售公司（會計依賴客戶管理）。 */
export const ACC_MODULES = ["crm", "inventory", "purchasing", "sales", "retail", "accounting"];

/**
 * 組出某個角色的 view。`navOpenGroups` 是後端算好的預設展開分組，測試要明確給（不從角色鍵推），
 * 才能確認前端只照後端給的值展開，不自己對照角色。
 */
export function roleView(role: keyof typeof PERMS, companyId = C1, csrf = "csrf-view", modules: string[] = ["crm"], navOpenGroups: string[] = []) {
  return {
    mode: "production",
    company: { id: companyId, name: companyId === C1 ? "好客商行" : companyId === C2 ? "第二間公司" : "客戶公司", tax_id: "04595257", industry: "retail" },
    roles: [role],
    // 後端給的角色白話名稱（測試用的假名稱，確認前端照登、不自己對照）
    role_labels: [`${role}（後端名稱）`],
    permissions: PERMS[role],
    modules,
    guide: null,
    csrf,
    // 後端依角色算好的預設展開分組（SP3 Task 1 契約）；由測試明確指定
    nav_open_groups: navOpenGroups,
  };
}

export function customer(id: string, over: Record<string, unknown> = {}) {
  return {
    id,
    name: `客戶${id}`,
    title: null,
    customer_id: null,
    case_id: null,
    status: null,
    notes: null,
    lost_reason: null,
    due_at: null,
    email: null,
    phone: null,
    amount_minor: null,
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-01T00:00:00Z",
    collection: "customers",
    row_version: 1,
    archived_at: null,
    ...over,
  };
}

export const TEMPLATES = {
  items: [
    { id: "retail", name: "零售", purpose: "門市與網路商店", modules: ["crm"], version: 1 },
    { id: "services", name: "服務業", purpose: "接案與維修", modules: ["crm"], version: 1 },
  ],
  defaults: { industry: "retail", company_name: "", public_demo: false, retention_hours: null },
};
