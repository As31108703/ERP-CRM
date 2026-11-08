<script setup lang="ts">
import { computed, onMounted, reactive, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccAction, VoucherListItem } from "../../../api/types";
import PageHead from "../../shared/PageHead.vue";
import { type AccOption, asApiError, fetchAccOptions } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import { fetchVouchers, yuan } from "./components/voucherApi";

/**
 * 傳票清單：依月份、狀態或關鍵字找傳票；每列是單號、日期、白話摘要與金額，點進去看明細。
 * 狀態名稱與篩選選項都來自後端；「新增傳票」只照清單輸出的 `create_actions` 顯示（後端依權限給）。
 */
const PAGE = 50;

const f = reactive({ month: "", status: "", q: "" });
const statuses = shallowRef<AccOption[]>([]);
const items = shallowRef<VoucherListItem[]>([]);
const createActions = shallowRef<AccAction[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const loadError = ref<ApiError | null>(null);
let seq = 0;

/** `<input type="month">` 的 `YYYY-MM` → 後端的 `yyyymm`。 */
const period = computed(() => f.month.replace("-", ""));

async function load(more = false): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  loadError.value = null;
  try {
    const res = await fetchVouchers({ period: period.value, status: f.status, q: f.q, cursor: more ? cursor.value : null, limit: PAGE });
    if (mine !== seq) return;
    items.value = more ? [...items.value, ...(res.items ?? [])] : (res.items ?? []);
    cursor.value = res.next_cursor ?? null;
    if (!more) createActions.value = (res.create_actions ?? []).filter((a) => a.verb === "create");
  } catch (err) {
    if (mine === seq) loadError.value = asApiError(err, "讀不到傳票，請稍後再試。");
  } finally {
    if (mine === seq) loading.value = false;
  }
}

onMounted(() => {
  void load();
  fetchAccOptions()
    .then((o) => (statuses.value = o.voucher_statuses))
    .catch(() => (statuses.value = []));
});
</script>

<template>
  <div class="ppage" data-testid="page-acc-vouchers">
    <PageHead code="JV" title="傳票" lead="每一筆進出的帳。單據過帳時系統會自動產生傳票；其他收支可以在這裡自己記。">
      <RouterLink to="/erp/accounting/posting-pending" class="btn" data-testid="voucher-pending-link">入帳待處理</RouterLink>
      <RouterLink v-for="a in createActions" :key="a.verb" :to="a.to || '/erp/accounting/vouchers/new'" class="btn btn--primary" data-testid="voucher-create">{{ a.label }}</RouterLink>
    </PageHead>

    <section class="ppage__section">
      <form class="ppage__inline" novalidate data-testid="voucher-filter" @submit.prevent="load()">
        <label class="field">
          <span class="field__label">月份</span>
          <input v-model="f.month" type="month" data-testid="voucher-filter-period" />
        </label>
        <label v-if="statuses.length" class="field">
          <span class="field__label">狀態</span>
          <select v-model="f.status" data-testid="voucher-filter-status">
            <option value="">全部</option>
            <option v-for="o in statuses" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">找單號或摘要</span>
          <input v-model="f.q" type="search" maxlength="60" data-testid="voucher-filter-q" />
        </label>
        <button type="submit" class="btn" :disabled="loading">查詢</button>
      </form>
      <PlainError :error="loadError" testid="voucher-load-error" />
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">沒有符合的傳票。</p>
      <ul class="ppage__list">
        <li v-for="r in items" :key="r.id" class="ppage__row" :data-testid="`voucher-row-${r.id}`">
          <div class="ppage__main">
            <RouterLink :to="`/erp/accounting/vouchers/${encodeURIComponent(r.id)}`" class="ppage__name">{{ r.doc_no || "草稿" }}</RouterLink>
            <span class="acc-vl__summary">{{ r.summary }}</span>
            <span class="ppage__meta">
              {{ r.voucher_date }} · {{ r.display_type }} · <span class="num">{{ yuan(r.total) }}</span> 元 · {{ r.status_label }}<template v-if="r.review_status_label"> · {{ r.review_status_label }}</template>
            </span>
            <span v-for="w in r.warnings ?? []" :key="w.code" class="ppage__meta">{{ w.label }}</span>
          </div>
        </li>
      </ul>
      <div v-if="cursor" class="ppage__actions">
        <button type="button" class="btn btn--ghost" :disabled="loading" data-testid="voucher-more" @click="load(true)">載入更多</button>
      </div>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.acc-vl__summary {
  overflow-wrap: anywhere;
}
</style>
