<script setup lang="ts">
import MoneyListPage from "./MoneyListPage.vue";
import { PAYMENT_CFG as C } from "./receiptConfig";

/** 付款清單（`/erp/money/payments`）。 */
const LINKS = [
  { to: "/erp/money/balances", label: "我們還欠誰" },
  { to: "/erp/money/checks", label: "支票" },
];
</script>

<template>
  <MoneyListPage :base="C.base" :kind="C.kind" :code="C.code" title="付款" lead="付錢給供應商時在這裡登記，系統會幫你把已付的單據勾掉。" :new-path="`${C.path}/new`" testid="payment" :links="LINKS" />
</template>
