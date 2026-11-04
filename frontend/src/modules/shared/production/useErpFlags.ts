import { onMounted, ref } from "vue";
import { get } from "../../../api/client";
import type { ItemOut, Page, WarehouseOut } from "../../../api/types";

/**
 * 逐步揭露：只有一個未封存倉庫時不顯示倉庫欄位；沒有任何批號管理商品時不顯示批號欄位。
 * 讀不到（例如沒有權限）時當作單倉、無批號。
 */
export function useErpFlags() {
  const multiWarehouse = ref(false);
  const hasLotItems = ref(false);
  const warehouses = ref<WarehouseOut[]>([]);

  async function reload(): Promise<void> {
    try {
      const res = await get<Page<WarehouseOut> | WarehouseOut[]>("/api/v1/inventory/warehouses");
      const rows = (Array.isArray(res) ? res : res.items).filter((w) => !w.archived_at);
      warehouses.value = rows;
      multiWarehouse.value = rows.length > 1;
    } catch {
      multiWarehouse.value = false;
    }
    try {
      const res = await get<Page<ItemOut>>("/api/v1/inventory/items?lot_tracked=true&limit=1");
      hasLotItems.value = res.items.length > 0;
    } catch {
      hasLotItems.value = false;
    }
  }
  onMounted(() => void reload());
  return { multiWarehouse, hasLotItems, warehouses, reload };
}
