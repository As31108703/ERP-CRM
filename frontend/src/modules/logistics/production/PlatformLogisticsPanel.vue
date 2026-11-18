<script setup lang="ts">
import { onMounted, ref } from "vue";
import type { LogToShip } from "../../../api/types";
import { erpErrorMessage } from "../../shared/production/errors";
import ConsignmentList from "./ConsignmentList.vue";
import { fetchToShip } from "./logisticsApi";

/**
 * 平台物流分頁：由平台安排物流的訂單（蝦皮店到店等）。單號與貨態隨平台訂單同步，這裡只看：
 * 還在等平台物流取件的訂單（`GET /logistics/to-ship?group=platform`），以及平台物流的託運單
 * （平台單號與後端的白話貨態 `label`）。
 */
const rows = ref<LogToShip[]>([]);
const loaded = ref(false);
const error = ref("");

onMounted(async () => {
  try {
    rows.value = await fetchToShip("platform");
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
});
</script>

<template>
  <div class="logp" data-testid="platform-panel">
    <p class="ppage__lead">這些訂單由平台安排物流，託運單號與貨態會隨平台訂單同步回來，不用在這裡帶回。</p>
    <section class="ppage__section">
      <h2 class="ppage__section-title">平台物流的託運單</h2>
      <ConsignmentList group="platform" show-tracking />
    </section>
    <section class="ppage__section">
      <h2 class="ppage__section-title">等平台物流取件</h2>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
      <p v-else-if="!rows.length" class="ppage__empty">目前沒有等平台物流取件的訂單。</p>
      <ul class="ppage__list">
        <li v-for="r in rows" :key="r.channel_order_id" class="ppage__row" :data-testid="`platform-row-${r.channel_order_id}`">
          <span class="ppage__main">
            <span class="ppage__name">{{ r.external_order_id }}</span>
            <span class="ppage__meta">{{ r.account_label ?? "" }}<template v-if="r.sales_order.doc_no">・{{ r.sales_order.doc_no }}</template></span>
          </span>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.logp {
  display: grid;
  gap: calc(var(--gap) * 1.25);
}
</style>
