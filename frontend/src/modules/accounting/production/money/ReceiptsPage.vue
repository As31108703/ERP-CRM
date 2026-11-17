<script setup lang="ts">
import MoneyListPage from "./MoneyListPage.vue";
import { RECEIPT_CFG as C } from "./receiptConfig";

/** 收款清單（`/erp/money/receipts`）。 */
const LINKS = [
  { to: "/erp/money/balances", label: "誰還欠我們" },
  { to: "/erp/money/checks", label: "支票" },
];
</script>

<template>
  <MoneyListPage :base="C.base" :kind="C.kind" :code="C.code" title="收款" lead="收到客戶的錢時在這裡登記，系統會幫你把已收的單據勾掉。" :new-path="`${C.path}/new`" testid="receipt" :links="LINKS" />
</template>
