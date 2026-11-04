<script setup lang="ts">
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { fmtQty } from "../../shared/production/qty";

/** 門市銷售單：由匯入產生並直接過帳，這裡只能查看與作廢（成本已結算的月份不能作廢）。 */
const cfg: DocConfig = {
  base: "/api/v1/retail/store-sales",
  kind: "rtl_store_sale",
  title: "門市銷售單",
  path: "/erp/retail/store-sales",
  writePermission: "retail:write",
  headerFields: [],
  columns: [],
  lines: "custom",
  noCreate: true,
};

type Line = Record<string, unknown>;
const PAY: Record<string, string> = { cash: "現金", card: "信用卡", other: "其他" };
const str = (v: unknown): string => (v === null || v === undefined ? "" : String(v));
const list = (v: unknown): string[] => (Array.isArray(v) ? v.map(String) : []);
const payments = (d: Record<string, unknown>): [string, string][] => Object.entries((d.payments ?? {}) as Record<string, unknown>).filter(([, n]) => Number(n) !== 0).map(([k, n]) => [PAY[k] ?? "其他", str(n)]);
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="匯入收銀機的銷售檔產生的銷售單。作廢後，同一批發票號碼可以重新匯入。">
    <template #lines="{ doc }">
      <template v-if="doc">
        <p class="ppage__meta" data-testid="sale-warehouse">門市：{{ doc.warehouse_name ?? "" }}　營業日：{{ doc.business_date ?? doc.doc_date }}</p>
        <table class="erp-lines" data-testid="sale-lines">
          <thead><tr><th>商品</th><th>數量</th><th>含稅金額</th><th>發票</th><th>付款</th></tr></thead>
          <tbody>
            <tr v-for="(l, i) in (doc.lines as Line[])" :key="i">
              <td>{{ l.item_name ?? l.description ?? "" }}</td>
              <td>{{ fmtQty(str(l.qty)) }}</td>
              <td>{{ str(l.amount) }}</td>
              <td>{{ l.invoice_no ?? "" }}</td>
              <td>{{ PAY[str(l.payment)] ?? "" }}</td>
            </tr>
          </tbody>
        </table>
        <p v-if="payments(doc).length" class="ppage__meta" data-testid="sale-payments">付款合計：<template v-for="[k, n] in payments(doc)" :key="k">{{ k }} {{ n }}　</template></p>
        <p class="ppage__meta" data-testid="sale-invoices">{{ doc.invoices_registered ? "發票已登錄" : "發票還沒登錄，請另外用「外部發票登錄」上傳收銀機的發票檔。" }}</p>
        <p v-if="list(doc.skipped_invoice_nos).length" class="ppage__meta">已略過的發票：{{ list(doc.skipped_invoice_nos).join("、") }}</p>
      </template>
    </template>
  </DocWorkbench>
</template>
