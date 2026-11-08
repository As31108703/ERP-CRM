<script setup lang="ts">
import { RouterLink } from "vue-router";
import type { AccTable } from "../../../../api/types";
import { cellText } from "./ledgerApi";
import "../money/money.css";

/**
 * 後端給的表格照登：欄名、哪一欄是金額都來自 `columns`，值來自每列的 `cells`。
 * 欄位 `link: true` 且該列有 `voucher_id` 時，連到那張傳票。
 */
withDefaults(defineProps<{ table: AccTable; testid?: string }>(), { testid: "acc-table" });
const voucherPath = (id: string) => `/erp/accounting/vouchers/${encodeURIComponent(id)}`;
</script>

<template>
  <div class="money-table-wrap">
    <table class="money-table" :data-testid="testid">
      <thead>
        <tr>
          <th v-for="c in table.columns" :key="c.key" scope="col" :class="{ num: c.numeric }">{{ c.label }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(r, i) in table.rows" :key="r.key ?? i" :data-testid="`${testid}-row`">
          <td v-for="c in table.columns" :key="c.key" :class="{ num: c.numeric }">
            <RouterLink v-if="c.link && r.voucher_id" :to="voucherPath(r.voucher_id)">{{ cellText(r.cells[c.key], c.numeric) }}</RouterLink>
            <template v-else>{{ cellText(r.cells[c.key], c.numeric) }}</template>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
