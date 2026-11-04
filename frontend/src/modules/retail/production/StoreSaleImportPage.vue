<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { RouterLink } from "vue-router";
import { downloadFile } from "../../../lib/download";
import PageHead from "../../shared/PageHead.vue";
import WorkerBanner from "../../shared/production/WorkerBanner.vue";
import ImportWizard, { type Batch } from "../../shared/production/ImportWizard.vue";
import { fmtQty } from "../../shared/production/qty";
import { useErpFlags } from "../../shared/production/useErpFlags";

/** 門市銷售匯入：選門市與商品欄位的種類，再丟收銀機匯出的檔案。 */
const flags = useErpFlags();
const stores = computed(() => flags.warehouses.value.filter((w) => w.kind === "store"));
const warehouseId = ref("");
const keyType = ref<"barcode" | "code">("barcode");
const result = ref<Batch | null>(null);
const wizardKey = ref(0);

watch(stores, (list) => {
  if (!warehouseId.value && list.length === 1) warehouseId.value = list[0].id;
});

interface Negative { item?: string; item_name?: string; warehouse?: string; warehouse_name?: string; after?: string | number; on_hand?: string | number }
const negatives = computed<Negative[]>(() => {
  const r = result.value?.result as { negative_items?: Negative[] } | null | undefined;
  return r?.negative_items ?? [];
});
const saleIds = computed<string[]>(() => {
  const r = result.value?.result as { store_sale_ids?: string[] } | null | undefined;
  return r?.store_sale_ids ?? [];
});
const params = computed(() => ({ warehouse_id: warehouseId.value, key_type: keyType.value }));

const sampleError = ref("");
async function sample(): Promise<void> {
  sampleError.value = (await downloadFile("/api/v1/retail/store-sales/sample.csv", "門市銷售範例.csv")) ?? "";
}

function again(): void {
  result.value = null;
  wizardKey.value += 1;
}
</script>

<template>
  <div class="ppage" data-testid="page-store-sale-import">
    <PageHead code="POS" title="匯入門市銷售" lead="把收銀機匯出的銷售檔丟進來，系統檢查沒問題後一次記成門市銷售單，並扣掉門市庫存。">
      <RouterLink to="/erp/retail/store-sales" class="btn">看門市銷售單</RouterLink>
    </PageHead>
    <WorkerBanner />
    <section v-if="!result" class="ppage__section">
      <p v-if="!stores.length" class="ppage__empty" data-testid="no-store">還沒有「門市」類型的倉庫。請先到<RouterLink to="/erp/warehouses">倉庫</RouterLink>新增門市，才能匯入門市銷售。</p>
      <template v-else>
        <label class="field">
          <span class="field__label">這份檔案是哪一家門市的？</span>
          <select v-model="warehouseId" data-testid="import-store">
            <option value="">（請選擇）</option>
            <option v-for="w in stores" :key="w.id" :value="w.id">{{ w.name }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">檔案裡的商品欄位是</span>
          <select v-model="keyType" data-testid="import-key-type">
            <option value="barcode">商品條碼</option>
            <option value="code">商品編號</option>
          </select>
        </label>
        <p class="ppage__meta"><button type="button" class="btn btn--sm btn--ghost" data-testid="import-sample" @click="sample">下載範例檔</button>，照這個格式整理，就不用再指定欄位。</p>
        <p v-if="sampleError" class="ppage__error" role="alert">{{ sampleError }}</p>
        <ImportWizard v-if="warehouseId" :key="wizardKey" kind="store_sale" :params="params" @done="result = $event" />
        <p v-else class="ppage__meta">請先選門市。</p>
      </template>
    </section>
    <section v-else class="ppage__section" data-testid="import-result">
      <h2 class="ppage__section-title">匯入完成</h2>
      <p>已建立 {{ saleIds.length }} 張門市銷售單。</p>
      <ul class="ppage__list">
        <li v-for="id in saleIds" :key="id" class="ppage__row"><RouterLink :to="`/erp/retail/store-sales/${encodeURIComponent(id)}`">查看門市銷售單</RouterLink></li>
      </ul>
      <div v-if="negatives.length" class="erp-void" role="status" data-testid="negative-items">
        <p>以下商品匯入後庫存變成負數（門市先賣後補），請記得補進貨或盤點：</p>
        <ul>
          <li v-for="(n, i) in negatives" :key="i">{{ n.item_name ?? n.item }}{{ n.warehouse_name ?? n.warehouse ? `（${n.warehouse_name ?? n.warehouse}）` : "" }}：庫存 {{ fmtQty(String(n.after ?? n.on_hand ?? "")) }}</li>
        </ul>
      </div>
      <p v-for="n in result.notices ?? []" :key="n" class="ppage__meta" data-testid="result-notice">{{ n }}</p>
      <button type="button" class="btn" data-testid="import-again" @click="again">再匯入另一份</button>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
