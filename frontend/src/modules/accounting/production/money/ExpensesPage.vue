<script setup lang="ts">
import MoneyListPage from "./MoneyListPage.vue";
import { MONEY_API } from "./moneyApi";

/** 費用清單（`/erp/money/expenses`）。 */
</script>

<template>
  <MoneyListPage :base="MONEY_API.expenses" kind="acc_expense" code="EX" title="費用" lead="房租、水電、文具、車資這類花費在這裡登記，可以直接拍發票或收據。" new-path="/erp/money/expenses/new" testid="expense" />
</template>
