export interface ErpRoute {
  path: string;
  name: string;
  title: string;
  permission: string;
  /** 這一頁要啟用的模組；平台功能（例如「從舊系統搬資料」，沒有 ModuleSpec）不給，只看權限。 */
  module?: string;
  component: () => Promise<unknown>;
  /** 傳給頁面元件的 props（例如開發者頁的 `mode`）。 */
  props?: Record<string, unknown>;
  /** 除了 `permission` 之外，這一頁的操作還需要的權限（守衛與入口按鈕用同一份判斷）。 */
  alsoRequires?: string[];
}

export type ErpGroup = "inventory" | "purchasing" | "sales" | "channels" | "einvoice" | "retail" | "manufacturing" | "costing" | "money" | "accounting";

export interface ErpNavItem {
  key: string;
  label: string;
  to: string;
  permission: string;
  module: string;
  group: ErpGroup;
  /** 選單圖示（`ui/icons.ts` 的鍵）；沒給時用模組名稱。 */
  icon?: string;
  /**
   * 只在公司的 view `nav_features` 含這個值時出現（後端依公司資料算好，例如有未封存的通路帳號是
   * `channel_accounts`）；沒給就不看這個條件。
   */
  feature?: string;
}

/** 正式版進銷存的頁面。後續前端任務只在這兩個陣列加項目。 */
export const ERP_ROUTES: ErpRoute[] = [
  { path: "/erp/items", name: "erp-items", title: "商品", permission: "inventory:read", module: "inventory", component: () => import("../../inventory/production/ItemsPage.vue") },
  { path: "/erp/warehouses", name: "erp-warehouses", title: "倉庫", permission: "inventory:read", module: "inventory", component: () => import("../../inventory/production/WarehousesPage.vue") },
  { path: "/erp/suppliers", name: "erp-suppliers", title: "供應商", permission: "purchasing:read", module: "purchasing", component: () => import("../../purchasing/production/SuppliersPage.vue") },
  { path: "/erp/channel-accounts", name: "erp-channel-accounts", title: "通路帳號", permission: "sales:read", module: "sales", component: () => import("../../sales/production/ChannelAccountsPage.vue") },
  { path: "/erp/inventory/stock", name: "erp-inv-stock", title: "庫存", permission: "inventory:read", module: "inventory", component: () => import("../../inventory/production/StockPage.vue") },
  { path: "/erp/inventory/openings/:id?", name: "erp-inv-openings", title: "期初開帳", permission: "inventory:read", module: "inventory", component: () => import("../../inventory/production/OpeningPage.vue") },
  { path: "/erp/inventory/transfers/:id?", name: "erp-inv-transfers", title: "調撥", permission: "inventory:read", module: "inventory", component: () => import("../../inventory/production/TransferPage.vue") },
  { path: "/erp/inventory/adjustments/:id?", name: "erp-inv-adjustments", title: "庫存調整", permission: "inventory:read", module: "inventory", component: () => import("../../inventory/production/AdjustPage.vue") },
  { path: "/erp/inventory/counts/:id?", name: "erp-inv-counts", title: "盤點", permission: "inventory:read", module: "inventory", component: () => import("../../inventory/production/CountPage.vue") },
  { path: "/erp/inventory/lots", name: "erp-inv-lots", title: "批號追溯", permission: "inventory:read", module: "inventory", component: () => import("../../inventory/production/LotTracePage.vue") },
  { path: "/erp/purchasing/orders/:id?", name: "erp-pur-orders", title: "採購單", permission: "purchasing:read", module: "purchasing", component: () => import("../../purchasing/production/PurchaseOrderPage.vue") },
  { path: "/erp/purchasing/receipts/:id?", name: "erp-pur-receipts", title: "進貨單", permission: "purchasing:read", module: "purchasing", component: () => import("../../purchasing/production/ReceiptPage.vue") },
  { path: "/erp/purchasing/returns/:id?", name: "erp-pur-returns", title: "進貨退出", permission: "purchasing:read", module: "purchasing", component: () => import("../../purchasing/production/PurchaseReturnPage.vue") },
  { path: "/erp/purchasing/replenishment", name: "erp-pur-replenishment", title: "補貨建議", permission: "purchasing:read", module: "purchasing", component: () => import("../../purchasing/production/ReplenishPage.vue") },
  { path: "/erp/sales/quotes/:id/print", name: "erp-sal-quote-print", title: "報價單列印", permission: "sales:read", module: "sales", component: () => import("../../sales/production/QuotePrint.vue") },
  { path: "/erp/sales/quotes/:id?", name: "erp-sal-quotes", title: "報價單", permission: "sales:read", module: "sales", component: () => import("../../sales/production/QuotePage.vue") },
  { path: "/erp/sales/orders/:id?", name: "erp-sal-orders", title: "訂單", permission: "sales:read", module: "sales", component: () => import("../../sales/production/SalesOrderPage.vue") },
  { path: "/erp/sales/shipments/:id?", name: "erp-sal-shipments", title: "出貨單", permission: "sales:read", module: "sales", component: () => import("../../sales/production/ShipmentPage.vue") },
  { path: "/erp/sales/returns/:id?", name: "erp-sal-returns", title: "銷貨退回", permission: "sales:read", module: "sales", component: () => import("../../sales/production/SalesReturnPage.vue") },
  { path: "/erp/retail/members", name: "erp-rtl-members", title: "會員", permission: "retail:read", module: "retail", component: () => import("../../retail/production/MembersPage.vue") },
  { path: "/erp/retail/price-rules", name: "erp-rtl-price-rules", title: "價格規則", permission: "retail:read", module: "retail", component: () => import("../../retail/production/PriceRulesPage.vue") },
  { path: "/erp/retail/store-sales/import", name: "erp-rtl-store-sale-import", title: "匯入門市銷售", permission: "retail:write", module: "retail", component: () => import("../../retail/production/StoreSaleImportPage.vue") },
  { path: "/erp/retail/store-sales/:id?", name: "erp-rtl-store-sales", title: "門市銷售單", permission: "retail:read", module: "retail", component: () => import("../../retail/production/StoreSalesPage.vue") },
  { path: "/erp/costing/close", name: "erp-cst-close", title: "成本結算", permission: "cost:read", module: "inventory", component: () => import("../../costing/production/CostClosePage.vue") },
  { path: "/erp/inventory/ledger/print", name: "erp-inv-ledger-print", title: "存貨明細帳列印", permission: "inventory:read", module: "inventory", component: () => import("../../costing/production/LedgerPrint.vue") },
  { path: "/erp/inventory/ledger", name: "erp-inv-ledger", title: "存貨明細帳", permission: "inventory:read", module: "inventory", component: () => import("../../costing/production/InventoryLedgerPage.vue") },
  { path: "/erp/events", name: "erp-events", title: "會計事件", permission: "cost:read", module: "inventory", component: () => import("../../company/EventsPage.vue") },
  { path: "/erp/manufacturing/boms", name: "erp-mfg-boms", title: "BOM", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/BomListPage.vue") },
  { path: "/erp/manufacturing/boms/:id", name: "erp-mfg-bom", title: "BOM", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/BomPage.vue") },
  { path: "/erp/manufacturing/explode", name: "erp-mfg-explode", title: "BOM 展開", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/BomExplodePage.vue") },
  { path: "/erp/manufacturing/work-orders/:id?", name: "erp-mfg-work-orders", title: "工單", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/WorkOrderPage.vue") },
  { path: "/erp/manufacturing/issues/:id?", name: "erp-mfg-issues", title: "領料單", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/IssuePage.vue") },
  { path: "/erp/manufacturing/returns/:id?", name: "erp-mfg-returns", title: "退料單", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/MaterialReturnPage.vue") },
  { path: "/erp/manufacturing/fg-receipts/:id?", name: "erp-mfg-fg-receipts", title: "完工入庫", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/FgReceiptPage.vue") },
  { path: "/erp/manufacturing/mrp", name: "erp-mfg-mrp", title: "物料需求規劃", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/MrpPage.vue") },
  { path: "/erp/manufacturing/wip-ledger/print", name: "erp-mfg-wip-ledger-print", title: "在製品明細帳列印", permission: "cost:read", module: "manufacturing", component: () => import("../../manufacturing/production/WipLedgerPrint.vue") },
  { path: "/erp/manufacturing/wip-ledger", name: "erp-mfg-wip-ledger", title: "在製品明細帳", permission: "cost:read", module: "manufacturing", component: () => import("../../manufacturing/production/WipLedgerPage.vue") },
  { path: "/erp/manufacturing/daily-report/print", name: "erp-mfg-daily-report-print", title: "生產日報表列印", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/DailyReportPrint.vue") },
  { path: "/erp/manufacturing/daily-report", name: "erp-mfg-daily-report", title: "生產日報表", permission: "manufacturing:read", module: "manufacturing", component: () => import("../../manufacturing/production/DailyReportPage.vue") },
  { path: "/erp/accounting/accounts", name: "erp-acc-accounts", title: "科目表", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/AccountsPage.vue") },
  { path: "/erp/accounting/bank-accounts", name: "erp-acc-bank-accounts", title: "銀行帳戶", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/BankAccountsPage.vue") },
  { path: "/erp/accounting/vouchers", name: "erp-acc-vouchers", title: "傳票", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/VouchersPage.vue") },
  { path: "/erp/accounting/vouchers/new", name: "erp-acc-voucher-new", title: "新增傳票", permission: "accounting:write", module: "accounting", component: () => import("../../accounting/production/VoucherPage.vue") },
  { path: "/erp/accounting/vouchers/:id", name: "erp-acc-voucher", title: "傳票", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/VoucherPage.vue") },
  { path: "/erp/accounting/posting-pending", name: "erp-acc-posting-pending", title: "入帳待處理", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/PostingPendingPage.vue") },
  { path: "/erp/accounting/opening", name: "erp-acc-opening", title: "期初餘額", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/OpeningWizardPage.vue") },
  { path: "/erp/accounting/books/:kind(journal|general|subsidiary)", name: "erp-acc-books", title: "帳簿", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/BooksPage.vue") },
  { path: "/erp/accounting/reports/:kind(trial-balance|income|balance-sheet|equity)", name: "erp-acc-reports", title: "報表", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/ReportsPage.vue") },
  { path: "/erp/accounting/closing", name: "erp-acc-closing", title: "月結", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/ClosingListPage.vue") },
  { path: "/erp/accounting/closing/:yyyymm(\\d{6})", name: "erp-acc-month-close", title: "月結", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/MonthClosePage.vue") },
  // 銀行對帳與撥款對帳（SP3 Task 17）：後端只有 recon:write 一個權限，讀寫都用它
  { path: "/erp/accounting/bank", name: "erp-acc-bank", title: "銀行對帳", permission: "recon:write", module: "accounting", component: () => import("../../accounting/production/BankPage.vue") },
  { path: "/erp/accounting/bank/:statementId", name: "erp-acc-bank-statement", title: "銀行對帳", permission: "recon:write", module: "accounting", component: () => import("../../accounting/production/BankStatementPage.vue") },
  { path: "/erp/accounting/payouts", name: "erp-acc-payouts", title: "撥款對帳", permission: "recon:write", module: "accounting", component: () => import("../../accounting/production/PayoutsPage.vue") },
  { path: "/erp/accounting/payouts/:id", name: "erp-acc-payout", title: "撥款對帳", permission: "recon:write", module: "accounting", component: () => import("../../accounting/production/PayoutPage.vue") },
  // 營業稅、進項發票、傳票確認、年結、封存與定期傳票（SP3 Task 22）
  { path: "/erp/accounting/vat", name: "erp-acc-vat", title: "營業稅", permission: "vat:read", module: "accounting", component: () => import("../../accounting/production/VatPage.vue") },
  { path: "/erp/accounting/vat/:period", name: "erp-acc-vat-period", title: "營業稅", permission: "vat:read", module: "accounting", component: () => import("../../accounting/production/VatPage.vue") },
  { path: "/erp/accounting/input-docs", name: "erp-acc-input-docs", title: "進項發票", permission: "vat:read", module: "accounting", component: () => import("../../accounting/production/InputDocsPage.vue") },
  { path: "/erp/accounting/input-docs/import", name: "erp-acc-input-import", title: "匯入大平台進項發票", permission: "vat:prepare", module: "accounting", component: () => import("../../accounting/production/InputImportPage.vue") },
  { path: "/erp/accounting/review", name: "erp-acc-review", title: "傳票確認", permission: "accounting:review", module: "accounting", component: () => import("../../accounting/production/ReviewPage.vue") },
  { path: "/erp/accounting/year-close/:fy(\\d{4})?", name: "erp-acc-year-close", title: "年結", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/YearClosePage.vue") },
  { path: "/erp/accounting/archives", name: "erp-acc-archives", title: "年度封存", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/ArchivesPage.vue") },
  { path: "/erp/accounting/recurring", name: "erp-acc-recurring", title: "定期傳票", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/RecurringPage.vue") },
  { path: "/erp/accounting/settings", name: "erp-acc-settings", title: "會計設定", permission: "accounting:read", module: "accounting", component: () => import("../../accounting/production/AccountingSettingsPage.vue") },
  // 收支（SP3 Task 11）：員工每天用的收款、付款、費用、欠款與支票
  { path: "/erp/money/receipts", name: "erp-money-receipts", title: "收款", permission: "arap:read", module: "accounting", component: () => import("../../accounting/production/money/ReceiptsPage.vue") },
  { path: "/erp/money/receipts/new", name: "erp-money-receipt-new", title: "新增收款", permission: "arap:write", module: "accounting", component: () => import("../../accounting/production/money/ReceiptPage.vue") },
  { path: "/erp/money/receipts/:id", name: "erp-money-receipt", title: "收款", permission: "arap:read", module: "accounting", component: () => import("../../accounting/production/money/ReceiptPage.vue") },
  { path: "/erp/money/payments", name: "erp-money-payments", title: "付款", permission: "arap:read", module: "accounting", component: () => import("../../accounting/production/money/PaymentsPage.vue") },
  { path: "/erp/money/payments/new", name: "erp-money-payment-new", title: "新增付款", permission: "arap:write", module: "accounting", component: () => import("../../accounting/production/money/PaymentPage.vue") },
  { path: "/erp/money/payments/:id", name: "erp-money-payment", title: "付款", permission: "arap:read", module: "accounting", component: () => import("../../accounting/production/money/PaymentPage.vue") },
  { path: "/erp/money/expenses", name: "erp-money-expenses", title: "費用", permission: "expense:write", module: "accounting", component: () => import("../../accounting/production/money/ExpensesPage.vue") },
  { path: "/erp/money/expenses/:id", name: "erp-money-expense", title: "費用", permission: "expense:write", module: "accounting", component: () => import("../../accounting/production/money/ExpensePage.vue") },
  { path: "/erp/money/balances", name: "erp-money-balances", title: "欠款", permission: "arap:read", module: "accounting", component: () => import("../../accounting/production/money/BalancesPage.vue") },
  { path: "/erp/money/checks", name: "erp-money-checks", title: "支票", permission: "arap:read", module: "accounting", component: () => import("../../accounting/production/money/ChecksPage.vue") },
  // 電子發票（SP4 Task 11）：發票清單與需要處理、發票明細、手動開立
  { path: "/erp/einvoice/invoices", name: "erp-einv-invoices", title: "發票", permission: "einvoice:read", module: "einvoice", component: () => import("../../einvoice/production/InvoicesPage.vue") },
  { path: "/erp/einvoice/invoices/:id", name: "erp-einv-invoice", title: "發票", permission: "einvoice:read", module: "einvoice", component: () => import("../../einvoice/production/InvoiceDetailPage.vue") },
  { path: "/erp/einvoice/issue", name: "erp-einv-issue", title: "手動開立發票", permission: "einvoice:issue", module: "einvoice", component: () => import("../../einvoice/production/ManualIssuePage.vue") },
  // 電子發票（SP4 Task 14）：設定精靈、字軌、通路發票模式、外部發票
  { path: "/erp/einvoice/setup", name: "erp-einv-setup", title: "電子發票設定", permission: "einvoice:manage", module: "einvoice", component: () => import("../../einvoice/production/SetupWizard.vue") },
  { path: "/erp/einvoice/tracks", name: "erp-einv-tracks", title: "字軌", permission: "einvoice:read", module: "einvoice", component: () => import("../../einvoice/production/TracksPage.vue") },
  { path: "/erp/einvoice/channel-modes", name: "erp-einv-channel-modes", title: "通路發票模式", permission: "einvoice:read", module: "einvoice", component: () => import("../../einvoice/production/ChannelModesPage.vue") },
  { path: "/erp/einvoice/external", name: "erp-einv-external", title: "外部發票", permission: "einvoice:register_external", module: "einvoice", component: () => import("../../einvoice/production/ExternalPage.vue") },
  // SP5 通路（R-24）：開發者頁與模擬模式的 /sandbox/developer 共用同一個元件，以 `mode` 區分
  // SP5 通路（Task 10）：通路頁（卡片、上傳平台報表、訂單與待處理）、平台訂單詳情、通路連線精靈
  { path: "/erp/channels", name: "erp-channels", title: "通路", permission: "channels:read", module: "channels", component: () => import("../../channels/production/ChannelsPage.vue") },
  { path: "/erp/channels/orders/:id", name: "erp-channel-order", title: "平台訂單", permission: "channels:read", module: "channels", component: () => import("../../channels/production/ChannelOrderPage.vue") },
  // 精靈第 2 步建立通路帳號（子專案 2 的 `channel_account.create`）要 `sales:write`
  { path: "/erp/channels/connect/:kind?", name: "erp-channel-connect", title: "新增通路", permission: "channels:manage", alsoRequires: ["sales:write"], module: "channels", component: () => import("../../channels/production/ConnectWizard.vue") },
  { path: "/erp/logistics/shipping", name: "erp-logistics-shipping", title: "出貨", permission: "logistics:read", module: "logistics", component: () => import("../../logistics/production/ShippingPage.vue") },
  { path: "/erp/logistics/accounts/new", name: "erp-logistics-account-new", title: "新增物流帳號", permission: "logistics:manage", module: "logistics", component: () => import("../../logistics/production/LogisticsAccountWizard.vue") },
  { path: "/erp/developer", name: "erp-developer", title: "開發者", permission: "developer:manage", module: "developer", component: () => import("../../developer/DeveloperPage.vue"), props: { mode: "production" } },
  // 老闆看板：有 arap:read 就能看（業務也看得到應收、應付兩張；其他數字由後端依 accounting:read 決定給不給）
  { path: "/erp/money/dashboard", name: "erp-money-dashboard", title: "老闆看板", permission: "arap:read", module: "accounting", component: () => import("../../accounting/production/money/DashboardPage.vue") },
  // 從舊系統搬資料（SP6 Task 7）：平台功能，每家正式模式公司都有，不看模組（裁定 R-2）
  { path: "/erp/migration", name: "erp-migration", title: "從舊系統搬資料", permission: "migration:read", component: () => import("../../migration/production/MigrationWizardPage.vue") },
];

export const ERP_NAV: ErpNavItem[] = [
  { key: "erp-items", label: "商品", to: "/erp/items", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-warehouses", label: "倉庫", to: "/erp/warehouses", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-suppliers", label: "供應商", to: "/erp/suppliers", permission: "purchasing:read", module: "purchasing", group: "purchasing" },
  { key: "erp-channel-accounts", label: "通路帳號", to: "/erp/channel-accounts", permission: "sales:read", module: "sales", group: "sales" },
  { key: "erp-inv-stock", label: "庫存現況", to: "/erp/inventory/stock", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-inv-openings", label: "期初開帳", to: "/erp/inventory/openings", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-inv-transfers", label: "調撥", to: "/erp/inventory/transfers", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-inv-adjustments", label: "庫存調整", to: "/erp/inventory/adjustments", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-inv-counts", label: "盤點", to: "/erp/inventory/counts", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-inv-lots", label: "批號追溯", to: "/erp/inventory/lots", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-pur-orders", label: "採購單", to: "/erp/purchasing/orders", permission: "purchasing:read", module: "purchasing", group: "purchasing" },
  { key: "erp-pur-receipts", label: "進貨單", to: "/erp/purchasing/receipts", permission: "purchasing:read", module: "purchasing", group: "purchasing" },
  { key: "erp-pur-returns", label: "進貨退出", to: "/erp/purchasing/returns", permission: "purchasing:read", module: "purchasing", group: "purchasing" },
  { key: "erp-pur-replenishment", label: "補貨建議", to: "/erp/purchasing/replenishment", permission: "purchasing:read", module: "purchasing", group: "purchasing" },
  { key: "erp-sal-quotes", label: "報價單", to: "/erp/sales/quotes", permission: "sales:read", module: "sales", group: "sales" },
  { key: "erp-sal-orders", label: "訂單", to: "/erp/sales/orders", permission: "sales:read", module: "sales", group: "sales" },
  { key: "erp-sal-shipments", label: "出貨單", to: "/erp/sales/shipments", permission: "sales:read", module: "sales", group: "sales" },
  { key: "erp-sal-returns", label: "銷貨退回", to: "/erp/sales/returns", permission: "sales:read", module: "sales", group: "sales" },
  { key: "erp-rtl-members", label: "會員", to: "/erp/retail/members", permission: "retail:read", module: "retail", group: "retail" },
  { key: "erp-rtl-price-rules", label: "價格規則", to: "/erp/retail/price-rules", permission: "retail:read", module: "retail", group: "retail" },
  { key: "erp-rtl-store-sale-import", label: "匯入門市銷售", to: "/erp/retail/store-sales/import", permission: "retail:write", module: "retail", group: "retail" },
  { key: "erp-rtl-store-sales", label: "門市銷售單", to: "/erp/retail/store-sales", permission: "retail:read", module: "retail", group: "retail" },
  { key: "erp-cst-close", label: "成本結算", to: "/erp/costing/close", permission: "cost:read", module: "inventory", group: "costing" },
  { key: "erp-inv-ledger", label: "存貨明細帳", to: "/erp/inventory/ledger", permission: "inventory:read", module: "inventory", group: "costing" },
  { key: "erp-events", label: "會計事件", to: "/erp/events", permission: "cost:read", module: "inventory", group: "costing" },
  { key: "erp-mfg-boms", label: "BOM", to: "/erp/manufacturing/boms", permission: "manufacturing:read", module: "manufacturing", group: "manufacturing" },
  { key: "erp-mfg-explode", label: "BOM 展開", to: "/erp/manufacturing/explode", permission: "manufacturing:read", module: "manufacturing", group: "manufacturing" },
  { key: "erp-mfg-work-orders", label: "工單", to: "/erp/manufacturing/work-orders", permission: "manufacturing:read", module: "manufacturing", group: "manufacturing" },
  { key: "erp-mfg-issues", label: "領料單", to: "/erp/manufacturing/issues", permission: "manufacturing:read", module: "manufacturing", group: "manufacturing" },
  { key: "erp-mfg-returns", label: "退料單", to: "/erp/manufacturing/returns", permission: "manufacturing:read", module: "manufacturing", group: "manufacturing" },
  { key: "erp-mfg-fg-receipts", label: "完工入庫", to: "/erp/manufacturing/fg-receipts", permission: "manufacturing:read", module: "manufacturing", group: "manufacturing" },
  { key: "erp-mfg-mrp", label: "物料需求規劃", to: "/erp/manufacturing/mrp", permission: "manufacturing:read", module: "manufacturing", group: "manufacturing" },
  { key: "erp-mfg-daily-report", label: "生產日報表", to: "/erp/manufacturing/daily-report", permission: "manufacturing:read", module: "manufacturing", group: "manufacturing" },
  { key: "erp-mfg-wip-ledger", label: "在製品明細帳", to: "/erp/manufacturing/wip-ledger", permission: "cost:read", module: "manufacturing", group: "costing" },
  // 電子發票
  { key: "erp-einv-invoices", label: "發票", to: "/erp/einvoice/invoices", permission: "einvoice:read", module: "einvoice", group: "einvoice", icon: "services" },
  { key: "erp-einv-issue", label: "手動開立", to: "/erp/einvoice/issue", permission: "einvoice:issue", module: "einvoice", group: "einvoice", icon: "services" },
  { key: "erp-einv-external", label: "外部發票", to: "/erp/einvoice/external", permission: "einvoice:register_external", module: "einvoice", group: "einvoice", icon: "services" },
  { key: "erp-einv-tracks", label: "字軌", to: "/erp/einvoice/tracks", permission: "einvoice:read", module: "einvoice", group: "einvoice", icon: "services" },
  { key: "erp-einv-channel-modes", label: "通路發票模式", to: "/erp/einvoice/channel-modes", permission: "einvoice:read", module: "einvoice", group: "einvoice", icon: "services", feature: "channel_accounts" },
  { key: "erp-einv-setup", label: "電子發票設定", to: "/erp/einvoice/setup", permission: "einvoice:manage", module: "einvoice", group: "einvoice", icon: "settings" },
  { key: "erp-channels", label: "通路訂單", to: "/erp/channels", permission: "channels:read", module: "channels", group: "channels", icon: "sales" },
  { key: "erp-logistics-shipping", label: "出貨", to: "/erp/logistics/shipping", permission: "logistics:read", module: "logistics", group: "channels", icon: "purchasing" },
  { key: "erp-developer", label: "開發者", to: "/erp/developer", permission: "developer:manage", module: "developer", group: "channels", icon: "developer" },
  // 員工每天用的收付款（畫面不出現記帳術語）；頁面由後續任務登記路由
  { key: "erp-money-receipts", label: "收款", to: "/erp/money/receipts", permission: "arap:write", module: "accounting", group: "money", icon: "money" },
  { key: "erp-money-payments", label: "付款", to: "/erp/money/payments", permission: "arap:write", module: "accounting", group: "money", icon: "money" },
  { key: "erp-money-expenses", label: "費用", to: "/erp/money/expenses", permission: "expense:write", module: "accounting", group: "money", icon: "money" },
  { key: "erp-money-balances", label: "欠款", to: "/erp/money/balances", permission: "arap:read", module: "accounting", group: "money", icon: "money" },
  { key: "erp-money-dashboard", label: "老闆看板", to: "/erp/money/dashboard", permission: "arap:read", module: "accounting", group: "money", icon: "reports" },
  // 會計（記帳士與會計預設展開，其他角色預設收合）
  { key: "erp-acc-vouchers", label: "傳票", to: "/erp/accounting/vouchers", permission: "accounting:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-posting-pending", label: "入帳待處理", to: "/erp/accounting/posting-pending", permission: "accounting:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-bank", label: "銀行對帳", to: "/erp/accounting/bank", permission: "recon:write", module: "accounting", group: "accounting", icon: "money" },
  // 有未封存的通路帳號才出現（後端的 view `nav_features` 含 channel_accounts）
  { key: "erp-acc-payouts", label: "撥款對帳", to: "/erp/accounting/payouts", permission: "recon:write", module: "accounting", group: "accounting", icon: "money", feature: "channel_accounts" },
  { key: "erp-acc-books", label: "帳簿", to: "/erp/accounting/books/journal", permission: "accounting:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-reports", label: "報表", to: "/erp/accounting/reports/trial-balance", permission: "accounting:read", module: "accounting", group: "accounting", icon: "reports" },
  { key: "erp-acc-closing", label: "月結", to: "/erp/accounting/closing", permission: "accounting:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-review", label: "傳票確認", to: "/erp/accounting/review", permission: "accounting:review", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-vat", label: "營業稅", to: "/erp/accounting/vat", permission: "vat:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-input-docs", label: "進項發票", to: "/erp/accounting/input-docs", permission: "vat:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-year-close", label: "年結", to: "/erp/accounting/year-close", permission: "accounting:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-recurring", label: "定期傳票", to: "/erp/accounting/recurring", permission: "accounting:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-archives", label: "年度封存", to: "/erp/accounting/archives", permission: "accounting:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-accounts", label: "科目表", to: "/erp/accounting/accounts", permission: "accounting:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-bank-accounts", label: "銀行帳戶", to: "/erp/accounting/bank-accounts", permission: "accounting:read", module: "accounting", group: "accounting", icon: "money" },
  { key: "erp-acc-opening", label: "期初餘額", to: "/erp/accounting/opening", permission: "accounting:read", module: "accounting", group: "accounting", icon: "accounting" },
  { key: "erp-acc-settings", label: "會計設定", to: "/erp/accounting/settings", permission: "accounting:read", module: "accounting", group: "accounting", icon: "settings" },
];

export interface ErpGroupInfo {
  title: string;
  code: string;
  /**
   * 可收合的分組。預設展開與否照後端 view 的 `nav_open_groups`（前端不對照角色），
   * 使用者自己展開或收合過的記在瀏覽器、以記下的為準。
   */
  collapsible?: boolean;
}

export const ERP_GROUP_LABELS: Record<ErpGroup, ErpGroupInfo> = {
  inventory: { title: "庫存", code: "INV" },
  purchasing: { title: "採購", code: "PUR" },
  sales: { title: "銷售", code: "SAL" },
  channels: { title: "通路", code: "CHN" },
  einvoice: { title: "電子發票", code: "EIV" },
  retail: { title: "零售", code: "RTL" },
  manufacturing: { title: "製造", code: "MFG" },
  costing: { title: "成本", code: "CST" },
  money: { title: "收支", code: "MNY" },
  accounting: { title: "會計", code: "ACC", collapsible: true },
};

/**
 * 單據種類（後端的資料表名稱，例如 `pur_return`）→ 單據頁網址的基底。後端沒有提供網址，
 * 由各單據頁的任務在這裡登記（例如 `DOC_PATHS.pur_return = "/erp/purchasing/returns"`）；
 * 沒登記的種類在流程列只顯示文字、不連結。
 */
export const DOC_PATHS: Record<string, string> = {
  inv_opening: "/erp/inventory/openings",
  inv_transfer: "/erp/inventory/transfers",
  inv_adjust: "/erp/inventory/adjustments",
  inv_count: "/erp/inventory/counts",
  pur_order: "/erp/purchasing/orders",
  pur_receipt: "/erp/purchasing/receipts",
  pur_return: "/erp/purchasing/returns",
  sal_quote: "/erp/sales/quotes",
  sal_order: "/erp/sales/orders",
  sal_shipment: "/erp/sales/shipments",
  sal_return: "/erp/sales/returns",
  rtl_store_sale: "/erp/retail/store-sales",
  mfg_bom: "/erp/manufacturing/boms",
  mfg_work_order: "/erp/manufacturing/work-orders",
  mfg_issue: "/erp/manufacturing/issues",
  mfg_material_return: "/erp/manufacturing/returns",
  mfg_fg_receipt: "/erp/manufacturing/fg-receipts",
  acc_voucher: "/erp/accounting/vouchers",
  acc_receipt: "/erp/money/receipts",
  acc_payment: "/erp/money/payments",
  acc_expense: "/erp/money/expenses",
};

/** 一種單據的清單頁（例如月結第 1 步「1 張進貨單草稿」連到進貨單清單）；沒登記的種類回 null。 */
export function docListPath(kind: string | null | undefined): string | null {
  return (kind && DOC_PATHS[kind]) || null;
}

export function docPath(kind: string, id: string): string | null {
  const base = DOC_PATHS[kind];
  return base ? `${base}/${encodeURIComponent(id)}` : null;
}

/**
 * 目前的公司能不能打開這一頁（與路由守衛同一個判斷：模組已啟用、有頁面權限與 `alsoRequires`）。
 * 頁面上連到別頁的按鈕都用這個判斷，入口與守衛不會不一致；不認得的路由名稱回 false。
 */
export function routeOpen(name: string, view: { modules: string[]; permissions: string[] } | null | undefined): boolean {
  const route = ERP_ROUTES.find((r) => r.name === name);
  if (!route || !view) return false;
  const perms = new Set(view.permissions);
  return (route.module === undefined || view.modules.includes(route.module)) && perms.has(route.permission) && (route.alsoRequires ?? []).every((p) => perms.has(p));
}

/**
 * 依公司啟用的模組與角色權限，把選單項目分組；沒有任何可看項目的群組不出現。
 * 帶 `feature` 的項目另外要 view 的 `nav_features` 含它（後端算好；沒給當作沒有）。
 */
export function erpNavGroups(
  items: ErpNavItem[],
  view: { modules: string[]; permissions: string[]; nav_features?: string[] },
): ({ group: ErpGroup; items: ErpNavItem[] } & ErpGroupInfo)[] {
  const perms = new Set(view.permissions);
  const features = new Set(view.nav_features ?? []);
  const out: ({ group: ErpGroup; items: ErpNavItem[] } & ErpGroupInfo)[] = [];
  for (const group of Object.keys(ERP_GROUP_LABELS) as ErpGroup[]) {
    const visible = items.filter((i) => i.group === group && view.modules.includes(i.module) && perms.has(i.permission) && (!i.feature || features.has(i.feature)));
    if (visible.length) out.push({ group, ...ERP_GROUP_LABELS[group], items: visible });
  }
  return out;
}
