<script setup lang="ts">
import { ref } from "vue";
import { RouterLink } from "vue-router";
import { get } from "../../../api/client";
import { authErrorMessage } from "../../../lib/authErrors";
import PageHead from "../../shared/PageHead.vue";
import ItemPicker from "../../shared/production/ItemPicker.vue";
import { docPath } from "../../shared/production/routes";
import { fmtQty } from "../../shared/production/qty";

/** 批號追溯：這個批號從哪些單據進來、出到哪些單據。 */
interface Leg { doc_kind: string; doc_id: string; doc_no: string; qty: string }
interface Trace { lot: { lot_no?: string; expiry_date?: string | null } | null; inbound: Leg[]; outbound: Leg[] }

const itemId = ref<string | null>(null);
const lotNo = ref("");
const result = ref<Trace | null>(null);
const error = ref("");

async function search(): Promise<void> {
  error.value = "";
  result.value = null;
  if (!itemId.value || !lotNo.value.trim()) {
    error.value = "請先選商品，並輸入批號。";
    return;
  }
  try {
    result.value = await get<Trace>(`/api/v1/inventory/lots/trace?item_id=${encodeURIComponent(itemId.value)}&lot_no=${encodeURIComponent(lotNo.value.trim())}`);
  } catch (err) {
    error.value = authErrorMessage(err);
  }
}
</script>

<template>
  <div class="ppage" data-testid="page-lots">
    <PageHead code="LOT" title="批號追溯" lead="輸入商品與批號，查這個批號的進貨來源與出貨去向。" />
    <section class="ppage__section">
      <form class="ppage__form" novalidate @submit.prevent="search">
        <label class="field"><span class="field__label">商品</span><ItemPicker v-model="itemId" /></label>
        <label class="field"><span class="field__label">批號</span><input v-model="lotNo" type="text" maxlength="60" data-testid="lot-no" /></label>
        <button type="submit" class="btn btn--primary" data-testid="lot-search">查詢</button>
      </form>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <template v-if="result">
        <p v-if="result.lot?.expiry_date" class="ppage__meta">有效期限 {{ result.lot.expiry_date }}</p>
        <div v-for="part in [{ title: '進來的單據', key: 'inbound' }, { title: '出去的單據', key: 'outbound' }] as const" :key="part.key">
          <h3>{{ part.title }}</h3>
          <p v-if="!result[part.key].length" class="ppage__empty">沒有紀錄。</p>
          <ul class="ppage__list" :data-testid="`lot-${part.key}`">
            <li v-for="l in result[part.key]" :key="`${l.doc_kind}-${l.doc_id}`" class="ppage__row">
              <RouterLink v-if="docPath(l.doc_kind, l.doc_id)" :to="docPath(l.doc_kind, l.doc_id)!">{{ l.doc_no }}</RouterLink>
              <span v-else>{{ l.doc_no }}</span>
              <span class="ppage__meta">{{ fmtQty(l.qty) }}</span>
            </li>
          </ul>
        </div>
      </template>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
