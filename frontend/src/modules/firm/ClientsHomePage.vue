<script setup lang="ts">
import { computed, ref } from "vue";
import { RouterLink, useRouter } from "vue-router";
import type { FirmClient } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { formatDateTime } from "../../lib/format";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import PageHead from "../shared/PageHead.vue";
import { clientExtras, clientSentence } from "./clientSummary";
import { useFirm } from "./useFirm";

/**
 * 客戶清單（記帳士的首頁）：列出委任中的客戶公司，點「進入」就切換到那家公司。
 * 負責人看到全部客戶；同仁只看到被指派的客戶。
 * 啟用會計的公司多一句待處理（待確認傳票、銀行未對、結帳到哪個月、401 狀態與截止日）。
 * 排序（例如「截止日最近」「待處理最多」）的選項與名稱由後端給；每頁 20 家由後端分頁。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const router = useRouter();
const clientsQuery = ref("page=1");
const { firmId, detail, clients, paging, loadError, loading, isOwner } = useFirm({ clients: true, clientsQuery });

function query(sort: string, page: number): void {
  const q = new URLSearchParams();
  if (sort) q.set("sort", sort);
  q.set("page", String(page));
  clientsQuery.value = q.toString();
}
const sortBy = (sort: string) => query(sort, 1);
const goPage = (page: number) => query(paging.value?.sort ?? "", page);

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
      <div v-if="paging?.sorts.length" class="clients-sort" role="group" aria-label="排序" data-testid="clients-sort">
        <span class="ppage__meta">排序：</span>
        <button
          v-for="o in paging.sorts"
          :key="o.value"
          type="button"
          class="btn btn--sm"
          :class="o.value === paging.sort ? 'btn--primary' : 'btn--ghost'"
          :aria-pressed="o.value === paging.sort"
          :data-testid="`clients-sort-${o.value}`"
          @click="sortBy(o.value)"
        >
          {{ o.label }}
        </button>
      </div>
      <p v-if="!loading && active.length === 0" class="ppage__empty">
        {{ isOwner ? "還沒有客戶。到「委任與邀請」寄邀請給客戶公司的老闆。" : "負責人還沒有指派客戶給你。" }}
      </p>
      <ul v-else class="ppage__list" data-testid="clients-list">
        <li v-for="c in active" :key="c.engagement_id" class="ppage__row">
          <div class="ppage__main">
            <span v-if="c.accounting" class="ppage__name" :data-testid="`client-summary-${c.company_id}`">{{ clientSentence(c.name, c.accounting) }}</span>
            <span v-else class="ppage__name">{{ c.name }}</span>
            <span v-if="c.accounting && clientExtras(c.accounting)" class="ppage__meta">{{ clientExtras(c.accounting) }}</span>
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
      <nav v-if="paging && paging.pages > 1" class="clients-pager" aria-label="分頁" data-testid="clients-pager">
        <button type="button" class="btn btn--sm" :disabled="paging.page <= 1 || loading" data-testid="clients-prev" @click="goPage(paging.page - 1)">上一頁</button>
        <span class="ppage__meta" data-testid="clients-page">第 {{ paging.page }} / {{ paging.pages }} 頁</span>
        <button type="button" class="btn btn--sm" :disabled="paging.page >= paging.pages || loading" data-testid="clients-next" @click="goPage(paging.page + 1)">下一頁</button>
      </nav>
    </section>
  </div>
</template>

<style scoped src="../company/prod.css"></style>
<style scoped>
.clients-sort,
.clients-pager {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
}
.clients-pager {
  justify-content: center;
}
</style>
