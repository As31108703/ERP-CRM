import { onMounted, ref, shallowRef, watch } from "vue";
import { get } from "../../../api/client";
import type { Page } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "./errors";

interface Row { id: string; row_version: number; archived_at: string | null }

/** 主檔清單的共同行為：搜尋、顯示已封存、載入更多、封存與還原（帶 `If-Match-Record`）。 */
export function useMasterList<T extends Row>(api: string, opts: { paged?: boolean; initialQuery?: string } = {}) {
  const store = useWorkspaceStore();
  const items = shallowRef<T[]>([]);
  const cursor = ref<string | null>(null);
  const loading = ref(false);
  const loadError = ref("");
  const error = ref("");
  /** `initialQuery`：開頁就帶入的搜尋文字（例如其他頁面連過來時網址的 `q`）。 */
  const q = ref(opts.initialQuery?.trim() ?? "");
  const searched = ref(q.value);
  const showArchived = ref(false);
  let seq = 0;

  async function load(more = false): Promise<void> {
    const mine = ++seq;
    loading.value = true;
    loadError.value = "";
    const params = new URLSearchParams();
    if (searched.value) params.set("q", searched.value);
    if (showArchived.value) params.set("include_archived", "true");
    if (more && cursor.value) params.set("cursor", cursor.value);
    if (opts.paged !== false) params.set("limit", "50");
    try {
      const qs = params.toString();
      const res = await get<Page<T> | { items: T[] }>(qs ? `${api}?${qs}` : api);
      if (mine !== seq) return;
      const page = { next_cursor: null, ...res } as Page<T>;
      const seen = new Set(more ? items.value.map((r) => r.id) : []);
      items.value = more ? [...items.value, ...page.items.filter((r) => !seen.has(r.id))] : page.items;
      cursor.value = page.next_cursor;
    } catch (err) {
      if (mine === seq) loadError.value = erpErrorMessage(err);
    } finally {
      if (mine === seq) loading.value = false;
    }
  }

  function search(): void {
    searched.value = q.value.trim();
    void load();
  }

  async function setArchived(row: T, archived: boolean): Promise<void> {
    if (store.busy) return;
    error.value = "";
    const res = await store.run("POST", `${api}/${encodeURIComponent(row.id)}/${archived ? "archive" : "restore"}`, {}, { localError: true, recordVersion: row.row_version });
    if (res === null) {
      error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
      return;
    }
    await load();
  }

  onMounted(() => void load());
  watch(showArchived, () => void load());
  return { items, cursor, loading, loadError, error, q, showArchived, load, search, setArchived };
}
