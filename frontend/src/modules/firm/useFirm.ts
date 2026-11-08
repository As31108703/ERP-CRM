import { computed, type Ref, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { get } from "../../api/client";
import type { FirmClient, FirmClientsPaging, FirmDetail, OutgoingInvite } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { FIRM_API } from "../company/production";

/**
 * 事務所頁共用：路徑上的事務所、我的角色、同仁與客戶清單。
 * 事務所端的 API 不在公司範圍內（不看 X-Company-Id），寫入只帶 csrf。
 */
export function useFirm(options: { clients?: boolean; clientsQuery?: Ref<string> } = {}) {
  const route = useRoute();
  const firmId = computed(() => (typeof route.params.firmId === "string" ? route.params.firmId : ""));
  const detail = ref<FirmDetail | null>(null);
  const clients = ref<FirmClient[]>([]);
  const outgoing = ref<OutgoingInvite[]>([]);
  /** 客戶清單的排序與分頁（帶 `clientsQuery` 時後端才分頁；排序名稱由後端給）。 */
  const paging = ref<FirmClientsPaging | null>(null);
  const loadError = ref("");
  const loading = ref(false);
  const isOwner = computed(() => detail.value?.role === "firm_owner");

  function clientsUrl(id: string): string {
    const q = options.clientsQuery?.value ?? "";
    return `${FIRM_API.firm(id)}/clients${q ? `?${q}` : ""}`;
  }

  async function load(): Promise<void> {
    const id = firmId.value;
    if (!id) return;
    loading.value = true;
    loadError.value = "";
    try {
      const [d, c] = await Promise.all([
        get<FirmDetail>(FIRM_API.firm(id)),
        options.clients ? get<{ clients: FirmClient[]; outgoing?: OutgoingInvite[] } & Partial<FirmClientsPaging>>(clientsUrl(id)) : Promise.resolve(null),
      ]);
      if (id !== firmId.value) return;
      detail.value = d;
      clients.value = c?.clients ?? [];
      outgoing.value = c?.outgoing ?? [];
      paging.value = c && typeof c.page === "number" ? { page: c.page, pages: c.pages ?? 1, sort: c.sort ?? "", sorts: c.sorts ?? [] } : null;
    } catch (err) {
      loadError.value = authErrorMessage(err);
    } finally {
      loading.value = false;
    }
  }

  /** 換到另一家事務所時，排序與分頁回到一開始的條件（不沿用上一家的第 N 頁）。 */
  const firstQuery = options.clientsQuery?.value ?? "";
  watch(
    [firmId, () => options.clientsQuery?.value ?? ""],
    ([id], old) => {
      const oldId = old?.[0];
      if (options.clientsQuery && oldId !== undefined && id !== oldId && options.clientsQuery.value !== firstQuery) {
        options.clientsQuery.value = firstQuery;
        return;
      }
      void load();
    },
    { immediate: true },
  );

  return { firmId, detail, clients, outgoing, paging, loadError, loading, isOwner, load };
}
