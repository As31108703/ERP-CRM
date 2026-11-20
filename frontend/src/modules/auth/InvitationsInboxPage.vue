<script setup lang="ts">
import { nextTick, onMounted, ref } from "vue";
import { useRouter } from "vue-router";
import { ApiError, get } from "../../api/client";
import type { InboxInvitation } from "../../api/types";
import { formatDateTime } from "../../lib/format";
import { AUTH_API, useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import PageHead from "../shared/PageHead.vue";

/**
 * 我的邀請（`/account/invitations`）：寄給這個帳號（已驗證的 email）、還沒接受的邀請（公司成員；雲端版另有
 * 事務所同仁）。邀請信延後寄出或沒收到時，登入後在這裡照樣可以接受。名稱、角色與錯誤訊息照登後端。
 * 接受公司的邀請後進入那家公司的首頁；事務所的邀請進入客戶清單。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const router = useRouter();

const items = ref<InboxInvitation[]>([]);
const loading = ref(true);
const loadError = ref("");
const error = ref("");
const busyId = ref<string | null>(null);
const errorEl = ref<HTMLElement | null>(null);

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = "";
  try {
    const res = await get<{ invitations: InboxInvitation[] }>(AUTH_API.invitations);
    items.value = res.invitations ?? [];
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : "讀不到邀請，請重新整理頁面。";
  } finally {
    loading.value = false;
  }
}
onMounted(load);

async function accept(inv: InboxInvitation): Promise<void> {
  if (busyId.value) return;
  busyId.value = `${inv.kind}:${inv.id}`;
  error.value = "";
  try {
    const joined = await auth.acceptInboxInvitation(inv.kind, inv.id);
    if (joined.companyId) {
      store.reset();
      await router.replace({ path: "/overview", force: true });
    } else if (joined.firmId) {
      await router.replace(`/firm/${encodeURIComponent(joined.firmId)}`);
    } else {
      await load();
    }
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : "接受邀請失敗，請再試一次。";
    await load();
    await nextTick();
    errorEl.value?.focus();
  } finally {
    busyId.value = null;
  }
}
</script>

<template>
  <div class="ppage" data-testid="page-invitations">
    <PageHead code="ACCOUNT · INVITATIONS" title="我的邀請" lead="寄給你的 email、還沒接受的邀請。接受後就會加入，不必再找邀請信。" />
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="invitations-load-error">{{ loadError }}</p>
    <p v-if="error" ref="errorEl" tabindex="-1" class="ppage__error" role="alert" data-testid="invitations-error">{{ error }}</p>
    <section class="ppage__section" :aria-busy="loading">
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__meta" data-testid="invitations-empty">目前沒有等待你接受的邀請。</p>
      <ul v-else class="ppage__list" data-testid="invitations-list">
        <li v-for="inv in items" :key="`${inv.kind}:${inv.id}`" class="ppage__row" :data-testid="`invitation-${inv.id}`">
          <div class="ppage__main">
            <span class="ppage__name">{{ inv.company_or_firm_name }}</span>
            <span class="ppage__meta">
              <template v-if="inv.inviter_name">{{ inv.inviter_name }} 邀請你，</template>角色：{{ inv.role_labels.join("、") }} · {{ formatDateTime(inv.expires_at) }} 前有效
            </span>
          </div>
          <button
            type="button"
            class="btn btn--primary btn--sm"
            :disabled="busyId !== null"
            :aria-label="`接受「${inv.company_or_firm_name}」的邀請`"
            :data-testid="`invitation-accept-${inv.id}`"
            @click="accept(inv)"
          >
            {{ busyId === `${inv.kind}:${inv.id}` ? "處理中…" : "接受" }}
          </button>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../company/prod.css"></style>
