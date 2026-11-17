<script setup lang="ts">
import { onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { ClosingPeriodOut } from "../../../api/types";
import PageHead from "../../shared/PageHead.vue";
import { asApiError } from "./components/accountingApi";
import { fetchClosing, taipeiDate } from "./components/ledgerApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";

/** 月結：每個月份的狀態（名稱由後端給）、誰在什麼時候結的；點月份進入那個月的月結步驟。 */
const items = shallowRef<ClosingPeriodOut[]>([]);
const loaded = ref(false);
const error = ref<ApiError | null>(null);

onMounted(async () => {
  try {
    items.value = await fetchClosing();
  } catch (err) {
    error.value = asApiError(err, "讀不到月份清單，請稍後再試。");
  } finally {
    loaded.value = true;
  }
});

const path = (p: string) => `/erp/accounting/closing/${encodeURIComponent(p)}`;
</script>

<template>
  <div class="ppage" data-testid="page-closing">
    <PageHead code="CLOSE" title="月結" lead="每個月份的結帳狀態。點月份看那個月的月結步驟。" />
    <PlainError :error="error" testid="closing-error" />
    <LoadingNote v-if="!loaded" testid="closing-loading" />
    <p v-if="loaded && !error && items.length === 0" class="ppage__empty" data-testid="closing-empty">還沒有任何月份。</p>
    <section v-if="items.length" class="ppage__section">
      <ul class="ppage__list">
        <li v-for="m in items" :key="m.period" class="ppage__row" :data-testid="`closing-row-${m.period}`">
          <div class="ppage__main">
            <RouterLink :to="path(m.period)" class="ppage__name">{{ m.period_label }}</RouterLink>
            <span v-if="m.locked_by_label" class="ppage__meta">{{ m.locked_by_label }}<template v-if="m.locked_at">，{{ taipeiDate(m.locked_at) }}</template></span>
          </div>
          <span class="ppage__meta">{{ m.status_label }}</span>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
