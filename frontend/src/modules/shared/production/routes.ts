export interface ErpRoute {
  path: string;
  name: string;
  title: string;
  permission: string;
  module: string;
  component: () => Promise<unknown>;
}

export type ErpGroup = "inventory" | "purchasing" | "sales" | "retail" | "manufacturing" | "costing";

export interface ErpNavItem {
  key: string;
  label: string;
  to: string;
  permission: string;
  module: string;
  group: ErpGroup;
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
];

export const ERP_GROUP_LABELS: Record<ErpGroup, { title: string; code: string }> = {
  inventory: { title: "庫存", code: "INV" },
  purchasing: { title: "採購", code: "PUR" },
  sales: { title: "銷售", code: "SAL" },
  retail: { title: "零售", code: "RTL" },
  manufacturing: { title: "製造", code: "MFG" },
  costing: { title: "成本", code: "CST" },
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
};

export function docPath(kind: string, id: string): string | null {
  const base = DOC_PATHS[kind];
  return base ? `${base}/${encodeURIComponent(id)}` : null;
}

/** 依公司啟用的模組與角色權限，把選單項目分組；沒有任何可看項目的群組不出現。 */
export function erpNavGroups(
  items: ErpNavItem[],
  view: { modules: string[]; permissions: string[] },
): { group: ErpGroup; title: string; code: string; items: ErpNavItem[] }[] {
  const perms = new Set(view.permissions);
  const out: { group: ErpGroup; title: string; code: string; items: ErpNavItem[] }[] = [];
  for (const group of Object.keys(ERP_GROUP_LABELS) as ErpGroup[]) {
    const visible = items.filter((i) => i.group === group && view.modules.includes(i.module) && perms.has(i.permission));
    if (visible.length) out.push({ group, ...ERP_GROUP_LABELS[group], items: visible });
  }
  return out;
}
