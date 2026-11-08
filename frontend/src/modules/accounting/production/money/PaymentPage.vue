<script setup lang="ts">
import CashDocPage from "./CashDocPage.vue";
import { PAYMENT_CFG } from "./receiptConfig";

/** 付款單：新增（`/erp/money/payments/new`）與檢視、確認、作廢。 */
</script>

<template>
  <CashDocPage :cfg="PAYMENT_CFG" />
</template>
