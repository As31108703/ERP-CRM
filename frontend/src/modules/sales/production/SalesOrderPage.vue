<script setup lang="ts">
import { ref } from "vue";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import EstimatedMargin from "../../shared/production/EstimatedMargin.vue";
import PartyBalanceBadge from "../../crm/PartyBalanceBadge.vue";
import { DATE_FIELD, NOTES_FIELD, PRICE_COLUMN, QTY_COLUMN } from "../../shared/production/docColumns";
import InvoicePanel from "../../einvoice/production/InvoicePanel.vue";
import MaskedValue from "../../../ui/MaskedValue.vue";
import { isMasked } from "../../privacy/production/privacyApi";

const cfg: DocConfig = {
  base: "/api/v1/sales/sales-orders",
  kind: "sal_order",
  title: "訂單",
  path: "/erp/sales/orders",
  writePermission: "sales:write",
  headerFields: [
    { key: "customer_id", label: "客戶", type: "customer", hint: "通路訂單的買方可以不填客戶。" },
    DATE_FIELD,
    { key: "delivery_date", label: "預計交貨日", type: "date" },
    { key: "warehouse_id", label: "出貨倉庫", type: "warehouse", emptyLabel: "（依客戶或公司的預設倉庫）" },
    { key: "payment_terms", label: "付款方式", type: "select", optionsFrom: "payment_terms" },
    { key: "price_includes_tax", label: "單價已含稅", type: "checkbox", sendIfChanged: true, hint: "不改的話，依對方的交易資料決定。" },
    { key: "order_discount", label: "整張折扣（元）", type: "number" },
    NOTES_FIELD,
  ],
  columns: [QTY_COLUMN, PRICE_COLUMN],
  priceField: "unit_price_minor",
  keepKeys: ["description", "tax_type", "discount_pct", "discount_minor", "remove_rule"],
  allowFraction: true,
  priceRules: true,
  listExport: { url: "/api/v1/sales/sales-orders/export", filename: "訂單.csv" },
  converts: (doc) =>
    doc.status === "confirmed" || doc.status === "partially_shipped"
      ? [{ key: "shipment", label: "轉出貨", base: "/api/v1/sales/shipments", path: "/erp/sales/shipments", body: (d) => ({ source_kind: "sal_order", source_id: d.id }) }]
      : [],
};

/** 訂單的買方快照（`{name, phone, email, address}`）；業務、倉管看到遮罩的電話與地址。 */
type Buyer = { name?: string | null; phone?: string | null; email?: string | null; address?: string | null };
function buyerOf(doc: Record<string, unknown> | null | undefined): Buyer | null {
  const b = doc?.buyer;
  if (!b || typeof b !== "object") return null;
  const buyer = b as Buyer;
  return buyer.name || buyer.phone || buyer.email || buyer.address ? buyer : null;
}

type Shortage = { item_id: string; shortfall: string; item_name?: string; warehouse_id?: string | null; warehouse_name?: string | null };
/** 同一項商品在不同倉庫各缺一筆，以商品加倉庫區分。 */
const shortageKey = (s: Shortage): string => `${s.item_id}:${s.warehouse_id ?? ""}`;
/** 缺貨清單的商品名稱：優先用後端的 item_name，沒有就從明細找，都沒有才說「某項商品」，不顯示識別碼。 */
function shortName(lines: Record<string, unknown>[], s: Shortage): string {
  if (s.item_name) return s.item_name;
  const hit = lines.find((l) => l.item_id === s.item_id);
  return String(hit?.item_name ?? hit?.description ?? "某項商品");
}
const deposit = ref("");
const depositError = ref("");
async function setDeposit(run: (verb: string, body?: Record<string, unknown>) => Promise<boolean>): Promise<void> {
  depositError.value = "";
  const text = deposit.value.trim();
  const n = Number(text);
  // 後端只收整數元（含稅）
  if (!/^\d+$/.test(text) || !(n > 0) || !Number.isSafeInteger(n)) {
    depositError.value = "訂金請輸入大於 0 的整數金額（含稅，元）。";
    return;
  }
  if (await run("set_deposit", { total: n })) deposit.value = "";
}
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="客戶下的訂單。確認後會保留庫存；出貨時按「轉出貨」，會帶入還沒出的數量。">
    <template #header-extra="{ doc }">
      <PartyBalanceBadge v-if="doc && typeof doc.customer_id === 'string' && doc.customer_id" party-kind="customer" :party-id="doc.customer_id" />
      <p v-if="doc && doc.channel_order_no" class="ppage__meta" data-testid="order-channel">通路訂單 {{ doc.channel_order_no }}</p>
      <p v-if="doc && doc.pii_restricted === true" class="ppage__meta" data-testid="order-buyer-restricted">買方個資已依當事人請求限制顯示，只有老闆、會計、記帳士看得到。</p>
      <dl v-else-if="doc && typeof doc.id === 'string' && buyerOf(doc)" class="order-buyer" data-testid="order-buyer">
        <template v-if="buyerOf(doc)!.name"><dt>買方</dt><dd>{{ buyerOf(doc)!.name }}</dd></template>
        <template v-if="buyerOf(doc)!.phone">
          <dt>電話</dt>
          <dd><MaskedValue :value="buyerOf(doc)!.phone" target-kind="sales_order" :target-id="doc.id" field="buyer.phone" :masked="isMasked(doc, 'buyer')" label="電話" /></dd>
        </template>
        <template v-if="buyerOf(doc)!.email"><dt>Email</dt><dd>{{ buyerOf(doc)!.email }}</dd></template>
        <template v-if="buyerOf(doc)!.address">
          <dt>地址</dt>
          <dd><MaskedValue :value="buyerOf(doc)!.address" target-kind="sales_order" :target-id="doc.id" field="buyer.address" :masked="isMasked(doc, 'buyer')" label="地址" /></dd>
        </template>
      </dl>
      <InvoicePanel
        v-if="doc && typeof doc.id === 'string' && doc.status !== 'draft'"
        source-kind="sales_order"
        :source-id="doc.id"
        :invoice-by="typeof doc.invoice_by === 'string' ? doc.invoice_by : null"
        :channel-account-id="typeof doc.channel_account_id === 'string' ? doc.channel_account_id : null"
        :at="typeof doc.doc_date === 'string' ? doc.doc_date : null"
        hide-empty
      />
      <div v-if="doc && Array.isArray(doc.shortages) && doc.shortages.length" class="erp-void" role="status" data-testid="order-shortages">
        <p>以下商品的可賣量不足，仍可確認訂單，但出貨前要先補貨：</p>
        <ul>
          <li v-for="s in (doc.shortages as Shortage[])" :key="shortageKey(s)">{{ shortName(doc.lines as Record<string, unknown>[], s) }}<template v-if="s.warehouse_name">（{{ s.warehouse_name }}）</template> 缺 {{ s.shortfall }}</li>
        </ul>
      </div>
    </template>
    <template #after-lines="{ doc }">
      <EstimatedMargin :doc="doc" />
    </template>
    <template #actions="{ doc, run, busy, canWrite }">
      <form v-if="canWrite && doc && (doc.status === 'confirmed' || doc.status === 'partially_shipped')" class="ppage__form" novalidate data-testid="deposit-form" @submit.prevent="setDeposit(run)">
        <label class="field"><span class="field__label">登記訂金（含稅，元）</span><input v-model="deposit" type="text" inputmode="numeric" data-testid="deposit-total" /></label>
        <p v-if="depositError" class="ppage__error" role="alert">{{ depositError }}</p>
        <button type="submit" class="btn" :disabled="busy" data-testid="deposit-save">登記訂金</button>
      </form>
    </template>
  </DocWorkbench>
</template>

<style scoped>
.order-buyer {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 2px 12px;
  margin: 8px 0;
}
.order-buyer dt {
  color: var(--ink-dim);
}
.order-buyer dd {
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
