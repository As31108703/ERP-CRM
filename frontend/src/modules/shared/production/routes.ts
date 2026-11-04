export interface ErpRoute {
  path: string;
  name: string;
  title: string;
  permission: string;
  module: string;
  component: () => Promise<unknown>;
}

export type ErpGroup = "inventory" | "purchasing" | "sales" | "retail" | "costing";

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
];

export const ERP_NAV: ErpNavItem[] = [
  { key: "erp-items", label: "商品", to: "/erp/items", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-warehouses", label: "倉庫", to: "/erp/warehouses", permission: "inventory:read", module: "inventory", group: "inventory" },
  { key: "erp-suppliers", label: "供應商", to: "/erp/suppliers", permission: "purchasing:read", module: "purchasing", group: "purchasing" },
  { key: "erp-channel-accounts", label: "通路帳號", to: "/erp/channel-accounts", permission: "sales:read", module: "sales", group: "sales" },
];

export const ERP_GROUP_LABELS: Record<ErpGroup, { title: string; code: string }> = {
  inventory: { title: "庫存", code: "INV" },
  purchasing: { title: "採購", code: "PUR" },
  sales: { title: "銷售", code: "SAL" },
  retail: { title: "零售", code: "RTL" },
  costing: { title: "成本", code: "CST" },
};

/** 單據頁的網址（流程列連結用）。 */
export function docPath(kind: string, id: string): string {
  return `/erp/${kind.replaceAll("_", "-")}/${encodeURIComponent(id)}`;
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
