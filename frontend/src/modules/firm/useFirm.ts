import { computed, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { get } from "../../api/client";
import type { FirmClient, FirmDetail, OutgoingInvite } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { FIRM_API } from "../company/production";

/**
 * 事務所頁共用：路徑上的事務所、我的角色、同仁與客戶清單。
 * 事務所端的 API 不在公司範圍內（不看 X-Company-Id），寫入只帶 csrf。
 */
export function useFirm(options: { clients?: boolean } = {}) {
  const route = useRoute();
  const firmId = computed(() => (typeof route.params.firmId === "string" ? route.params.firmId : ""));
  const detail = ref<FirmDetail | null>(null);
  const clients = ref<FirmClient[]>([]);
  const outgoing = ref<OutgoingInvite[]>([]);
  const loadError = ref("");
  const loading = ref(false);
  const isOwner = computed(() => detail.value?.role === "firm_owner");

  async function load(): Promise<void> {
    const id = firmId.value;
    if (!id) return;
    loading.value = true;
    loadError.value = "";
    try {
      const [d, c] = await Promise.all([
        get<FirmDetail>(FIRM_API.firm(id)),
        options.clients ? get<{ clients: FirmClient[]; outgoing?: OutgoingInvite[] }>(`${FIRM_API.firm(id)}/clients`) : Promise.resolve(null),
      ]);
      if (id !== firmId.value) return;
      detail.value = d;
      clients.value = c?.clients ?? [];
      outgoing.value = c?.outgoing ?? [];
    } catch (err) {
      loadError.value = authErrorMessage(err);
    } finally {
      loading.value = false;
    }
  }

  watch(firmId, () => void load(), { immediate: true });

  return { firmId, detail, clients, outgoing, loadError, loading, isOwner, load };
}
