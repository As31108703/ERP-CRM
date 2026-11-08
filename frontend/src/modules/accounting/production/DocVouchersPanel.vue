<script setup lang="ts">
import { ref, shallowRef, watch } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { VoucherListItem } from "../../../api/types";
import { asApiError } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import { fetchVouchers } from "./components/voucherApi";

/** 單據頁「更多」裡的「這張單據產生的傳票」：單號加摘要，點了打開傳票。只在有會計讀取權限時放進單據頁。 */
const props = defineProps<{ docKind: string; docId: string }>();

const items = shallowRef<VoucherListItem[]>([]);
const loaded = ref(false);
const error = ref<ApiError | null>(null);
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  error.value = null;
  try {
    const res = await fetchVouchers({ source_doc_kind: props.docKind, source_doc_id: props.docId });
    if (mine !== seq) return;
    items.value = res.items ?? [];
  } catch (err) {
    if (mine === seq) error.value = asApiError(err, "讀不到這張單據的傳票。");
  } finally {
    if (mine === seq) loaded.value = true;
  }
}
watch(() => [props.docKind, props.docId], () => void load(), { immediate: true });
</script>

<template>
  <section class="acc-dv" data-testid="doc-vouchers">
    <h2 class="acc-dv__title">這張單據產生的傳票</h2>
    <PlainError :error="error" testid="doc-vouchers-error" />
    <p v-if="loaded && !error && items.length === 0" class="acc-dv__empty">還沒有產生傳票（單據過帳後，系統會在背景自動入帳）。</p>
    <ul v-if="items.length" class="acc-dv__list">
      <li v-for="v in items" :key="v.id">
        <RouterLink :to="`/erp/accounting/vouchers/${encodeURIComponent(v.id)}`" class="num" :data-testid="`doc-voucher-${v.id}`">{{ v.doc_no || "草稿" }}</RouterLink>
        <span class="acc-dv__summary">{{ v.summary }}</span>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.acc-dv {
  display: grid;
  gap: 6px;
}
.acc-dv__title {
  margin: 0;
  font-size: 1rem;
}
.acc-dv__empty {
  margin: 0;
  font-size: 0.9rem;
  color: var(--ink-dim);
}
.acc-dv__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 4px;
}
.acc-dv__list li {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
}
.acc-dv__summary {
  overflow-wrap: anywhere;
  color: var(--ink-dim);
}
</style>
