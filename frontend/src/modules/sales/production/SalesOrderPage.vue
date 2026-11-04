<script setup lang="ts">
import { ref } from "vue";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { DATE_FIELD, NOTES_FIELD, PRICE_COLUMN, QTY_COLUMN } from "../../shared/production/docColumns";

const cfg: DocConfig = {
  base: "/api/v1/sales/sales-orders",
  kind: "sal_order",
  title: "訂單",
  path: "/erp/sales/orders",
  writePermission: "sales:write",
  headerFields: [
    { key: "customer_id", label: "客戶", type: "customer", required: true },
    DATE_FIELD,
    { key: "delivery_date", label: "預計交貨日", type: "date" },
    { key: "warehouse_id", label: "出貨倉庫", type: "warehouse" },
    { key: "payment_terms", label: "付款方式", type: "select", options: [{ value: "cash", label: "現金／當場付清" }, { value: "monthly", label: "月結" }] },
    { key: "price_includes_tax", label: "單價已含稅", type: "checkbox" },
    { key: "order_discount", label: "整張折扣（元）", type: "number" },
    NOTES_FIELD,
  ],
  columns: [QTY_COLUMN, PRICE_COLUMN],
  priceField: "unit_price_minor",
  keepKeys: ["description", "tax_type", "discount_pct", "remove_rule"],
  allowFraction: true,
  converts: (doc) =>
    doc.status === "confirmed" || doc.status === "partially_shipped"
      ? [{ key: "shipment", label: "轉出貨", base: "/api/v1/sales/shipments", path: "/erp/sales/shipments", body: (d) => ({ source_kind: "sal_order", source_id: d.id }) }]
      : [],
};

type Shortage = { item_id: string; shortfall: string; item_name?: string };
const deposit = ref("");
const depositError = ref("");
async function setDeposit(run: (verb: string, body?: Record<string, unknown>) => Promise<boolean>): Promise<void> {
  depositError.value = "";
  const n = Number(deposit.value);
  if (!/^\d+(\.\d{1,2})?$/.test(deposit.value.trim()) || !(n > 0)) {
    depositError.value = "訂金請輸入大於 0 的含稅金額（元）。";
    return;
  }
  if (await run("set_deposit", { total: n })) deposit.value = "";
}
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="客戶下的訂單。確認後會保留庫存；出貨時按「轉出貨」，會帶入還沒出的數量。">
    <template #header-extra="{ doc }">
      <p v-if="doc && doc.channel_order_no" class="ppage__meta" data-testid="order-channel">通路訂單 {{ doc.channel_order_no }}</p>
      <div v-if="doc && Array.isArray(doc.shortages) && doc.shortages.length" class="erp-void" role="status" data-testid="order-shortages">
        <p>以下商品的可賣量不足，仍可確認訂單，但出貨前要先補貨：</p>
        <ul>
          <li v-for="s in (doc.shortages as Shortage[])" :key="s.item_id">{{ s.item_name ?? s.item_id }} 缺 {{ s.shortfall }}</li>
        </ul>
      </div>
    </template>
    <template #actions="{ doc, run, busy }">
      <form v-if="doc && (doc.status === 'confirmed' || doc.status === 'partially_shipped')" class="ppage__form" novalidate data-testid="deposit-form" @submit.prevent="setDeposit(run)">
        <label class="field"><span class="field__label">登記訂金（含稅，元）</span><input v-model="deposit" type="text" inputmode="decimal" data-testid="deposit-total" /></label>
        <p v-if="depositError" class="ppage__error" role="alert">{{ depositError }}</p>
        <button type="submit" class="btn" :disabled="busy" data-testid="deposit-save">登記訂金</button>
      </form>
    </template>
  </DocWorkbench>
</template>
