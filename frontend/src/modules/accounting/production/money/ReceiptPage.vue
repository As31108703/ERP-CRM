<script setup lang="ts">
import CashDocPage from "./CashDocPage.vue";
import { RECEIPT_CFG } from "./receiptConfig";

/** 收款單：新增（`/erp/money/receipts/new`）與檢視、確認、作廢。 */
</script>

<template>
  <CashDocPage :cfg="RECEIPT_CFG" />
</template>
