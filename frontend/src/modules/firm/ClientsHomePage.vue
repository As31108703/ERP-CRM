<script setup lang="ts">
import { computed, ref } from "vue";
import { RouterLink, useRouter } from "vue-router";
import type { FirmClient } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { formatDateTime } from "../../lib/format";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import PageHead from "../shared/PageHead.vue";
import { useFirm } from "./useFirm";

/**
 * 客戶清單（記帳士的首頁）：列出委任中的客戶公司，點「進入」就切換到那家公司。
 * 負責人看到全部客戶；同仁只看到被指派的客戶。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const router = useRouter();
const { firmId, detail, clients, loadError, loading, isOwner } = useFirm({ clients: true });

const active = computed(() => clients.value.filter((c) => c.engagement_status === "active"));
const inbox = computed(() => clients.value.filter((c) => c.engagement_status === "pending" && c.initiated_by === "company"));
const entering = ref<string | null>(null);
const error = ref("");

/** 進入客戶公司：同 Task 9 的切換流程（換 csrf、丟掉上一家公司的資料、重新讀取）。 */
async function enter(c: FirmClient): Promise<void> {
  if (entering.value) return;
  entering.value = c.company_id;
  error.value = "";
  try {
    await auth.switchCompany(c.company_id);
    store.reset();
    await store.ready();
    const view = store.companyView;
    const crm = view?.modules.includes("crm") && view.permissions.includes("crm:read");
    await router.push(crm ? "/m/crm" : "/company");
  } catch (err) {
    error.value = authErrorMessage(err);
  } finally {
    entering.value = null;
  }
}
</script>

<template>
  <div class="ppage" data-testid="page-firm-clients">
    <PageHead code="FIRM · CLIENTS" title="客戶清單" :lead="detail ? `${detail.firm.name}的客戶公司。點「進入」就能查看那家公司的資料。` : '你負責的客戶公司。'" />
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>

    <p v-if="isOwner && inbox.length" class="ppage__ok" role="status">
      有 {{ inbox.length }} 家公司邀請你們委任。
      <RouterLink :to="`/firm/${firmId}/engagements`">去看看</RouterLink>
    </p>

    <section class="ppage__section">
      <p v-if="!loading && active.length === 0" class="ppage__empty">
        {{ isOwner ? "還沒有客戶。到「委任與邀請」寄邀請給客戶公司的老闆。" : "負責人還沒有指派客戶給你。" }}
      </p>
      <ul v-else class="ppage__list" data-testid="clients-list">
        <li v-for="c in active" :key="c.engagement_id" class="ppage__row">
          <div class="ppage__main">
            <span class="ppage__name">{{ c.name }}</span>
            <span class="ppage__meta">
              統一編號 <span class="num">{{ c.tax_id }}</span>
              <template v-if="c.activated_at"> · {{ formatDateTime(c.activated_at) }} 開始委任</template>
            </span>
          </div>
          <span v-if="c.company_id === auth.activeCompanyId" class="badge badge--accent">目前所在</span>
          <button
            type="button"
            class="btn btn--sm btn--primary"
            :disabled="entering !== null"
            :data-testid="`client-open-${c.company_id}`"
            @click="enter(c)"
          >
            {{ entering === c.company_id ? "進入中…" : "進入" }}
          </button>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../company/prod.css"></style>
