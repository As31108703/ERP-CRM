<script setup lang="ts">
import type { ProfileForm } from "./tradeProfile";
import type { ErpOption } from "./useErpOptions";

/**
 * 交易資料欄位（客戶與供應商共用）。`bank`：顯示銀行帳號；`shipping`：顯示收貨地址。
 * `terms`：付款方式的選項（頁面以 `useErpOptions` 讀 `/erp/options` 的 `payment_terms` 傳下來；
 * 前端不另存名稱）。
 */
defineProps<{ form: ProfileForm; prefix: string; terms: ErpOption[]; disabled?: boolean; bank?: boolean; shipping?: boolean }>();
</script>

<template>
  <label class="field">
    <span class="field__label">統一編號</span>
    <input v-model="form.tax_id" type="text" maxlength="20" :disabled="disabled" :data-testid="`${prefix}-field-tax_id`" />
  </label>
  <label class="field">
    <span class="field__label">付款方式</span>
    <select v-model="form.payment_terms" :disabled="disabled" :data-testid="`${prefix}-field-payment_terms`">
      <option v-for="o in terms" :key="o.value" :value="o.value">{{ o.label }}</option>
    </select>
  </label>
  <label v-if="form.payment_terms === 'monthly'" class="field">
    <span class="field__label">帳期天數</span>
    <input v-model="form.terms_days" type="text" inputmode="numeric" maxlength="3" :disabled="disabled" :data-testid="`${prefix}-field-terms_days`" />
  </label>
  <details class="field">
    <summary>更多</summary>
    <label class="field">
      <span class="field__label">編號</span>
      <input v-model="form.code" type="text" maxlength="40" placeholder="不填由系統產生" :disabled="disabled" :data-testid="`${prefix}-field-code`" />
    </label>
    <label class="field">
      <span class="field__label">發票抬頭</span>
      <input v-model="form.invoice_title" type="text" maxlength="200" :disabled="disabled" :data-testid="`${prefix}-field-invoice_title`" />
    </label>
    <label class="field">
      <span class="field__label">帳單地址</span>
      <input v-model="form.billing_address" type="text" maxlength="200" :disabled="disabled" :data-testid="`${prefix}-field-billing_address`" />
    </label>
    <label v-if="shipping" class="field">
      <span class="field__label">收貨地址</span>
      <input v-model="form.shipping_address" type="text" maxlength="200" :disabled="disabled" :data-testid="`${prefix}-field-shipping_address`" />
    </label>
    <label class="ppage__check"><input v-model="form.price_includes_tax" type="checkbox" :disabled="disabled" /> 報價與單價含稅</label>
  </details>
  <fieldset v-if="bank" class="field">
    <legend class="field__label">銀行帳號</legend>
    <div v-for="(b, i) in form.banks" :key="i" class="ppage__inline">
      <label class="field">
        <span class="field__label">銀行代號</span>
        <input v-model="b.bank_code" type="text" inputmode="numeric" maxlength="3" :disabled="disabled" :data-testid="`${prefix}-bank_code-${i}`" />
      </label>
      <label class="field">
        <span class="field__label">帳號</span>
        <input v-model="b.account_no" type="text" inputmode="numeric" maxlength="30" :disabled="disabled" :data-testid="`${prefix}-account_no-${i}`" />
      </label>
      <button type="button" class="btn btn--sm btn--ghost" :disabled="disabled" @click="form.banks.splice(i, 1)">移除</button>
    </div>
    <button type="button" class="btn btn--sm" :disabled="disabled" :data-testid="`${prefix}-add-bank`" @click="form.banks.push({ bank_code: '', account_no: '' })">新增銀行帳號</button>
  </fieldset>
</template>
