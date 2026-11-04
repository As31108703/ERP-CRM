import { ref } from "vue";
import { get } from "../../../api/client";
import type { Page } from "../../../api/types";

interface Opt { value: string; label: string }

/** 單據表頭的供應商、客戶下拉：只在表頭有這種欄位時才讀；讀不到（沒有權限）時下拉為空。 */
export function useParties() {
  const suppliers = ref<Opt[]>([]);
  const customers = ref<Opt[]>([]);
  const asked = new Set<string>();

  async function loadInto(target: typeof suppliers, url: string): Promise<void> {
    try {
      const res = await get<Page<{ id: string; name: string; archived_at?: string | null }>>(url);
      target.value = res.items.filter((r) => !r.archived_at).map((r) => ({ value: r.id, label: r.name }));
    } catch {
      target.value = [];
    }
  }

  function ensure(types: string[]): void {
    if (types.includes("supplier") && !asked.has("supplier")) {
      asked.add("supplier");
      void loadInto(suppliers, "/api/v1/purchasing/suppliers?limit=200");
    }
    if (types.includes("customer") && !asked.has("customer")) {
      asked.add("customer");
      void loadInto(customers, "/api/v1/crm/records?collection=customers&limit=200");
    }
  }
  return { suppliers, customers, ensure };
}
