<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { ReconciliationOut } from "../../../api/types";
import { asApiError } from "./components/accountingApi";
import { inAppPath } from "./components/links";
import PlainError from "./components/PlainError.vue";
import { fetchReconciliation } from "./components/reconApi";
import { yuan } from "./components/voucherApi";
import "./money/money.css";

/**
 * 銀行調節表：後端照順序給好每一列（帳上餘額、在途存款、未兌現付款、未入帳的對帳單明細、對帳單餘額、差額），
 * 前端照列，不自己加減；最後一列差額為 0（`difference === 0`）時打勾。
 */
const props = defineProps<{ bankAccountId: string; period: string }>();

const month = ref("");
const data = shallowRef<ReconciliationOut | null>(null);
const error = ref<ApiError | null>(null);
let seq = 0;

/** `YYYYMM` ↔ `<input type="month">` 的 `YYYY-MM`。 */
const toInput = (p: string) => (/^\d{6}$/.test(p) ? `${p.slice(0, 4)}-${p.slice(4)}` : "");
const fromInput = (v: string) => v.replace("-", "");

async function load(): Promise<void> {
  const period = fromInput(month.value);
  const mine = ++seq;
  if (!props.bankAccountId || !/^\d{6}$/.test(period)) {
    // 清掉月份時不留下前一個月的表
    data.value = null;
    error.value = null;
    return;
  }
  error.value = null;
  try {
    const out = await fetchReconciliation(props.bankAccountId, period);
    if (mine === seq) data.value = out;
  } catch (err) {
    if (mine === seq) {
      data.value = null;
      error.value = asApiError(err, "讀不到調節表，請稍後再試。");
    }
  }
}

watch(
  () => [props.bankAccountId, props.period],
  () => {
    month.value = toInput(props.period);
    void load();
  },
  { immediate: true },
);

const rows = computed(() => data.value?.rows ?? []);
const balanced = computed(() => data.value?.difference === 0);
const isLast = (i: number) => i === rows.value.length - 1;
</script>

<template>
  <section class="ppage__section" data-testid="recon-panel">
    <h2 class="ppage__section-title">銀行調節表</h2>
    <p class="ppage__lead">把帳上的餘額和銀行對帳單的餘額放在一起對：中間差的每一筆都列出來，最後差額要是 0。</p>
    <label class="field">
      <span class="field__label">月份</span>
      <input v-model="month" type="month" data-testid="recon-month" @change="load" />
    </label>
    <PlainError :error="error" testid="recon-error" />
    <template v-if="data">
      <p class="ppage__meta">{{ data.period_label }}</p>
      <div class="money-table-wrap">
        <table class="money-table recon-table" data-testid="recon-table">
          <tbody>
            <tr v-for="(r, i) in rows" :key="r.key" :class="`recon-row--${r.kind}`">
              <td>
                <template v-if="r.date">{{ r.date }} </template>
                <RouterLink v-if="inAppPath(r.link)" :to="inAppPath(r.link)!">{{ r.label }}</RouterLink>
                <template v-else>{{ r.label }}</template>
              </td>
              <td>
                <span v-if="r.amount !== null" class="num">{{ yuan(r.amount) }}</span>
                <template v-if="isLast(i)">
                  <span v-if="balanced" class="recon-ok" role="img" aria-label="差額為 0，對上了" data-testid="recon-balanced"> ✓</span>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-if="!balanced" class="ppage__error" role="status" data-testid="recon-unbalanced">
        差額 <span class="num">{{ yuan(data.difference) }}</span> 元，還沒對上。請先處理還沒對上的明細，再看一次這張表。
      </p>
    </template>
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.recon-row--section td {
  font-weight: 600;
  padding-top: 12px;
}
.recon-row--detail td:first-child {
  padding-left: 24px;
  color: var(--ink-dim);
}
.recon-row--total td {
  font-weight: 700;
  border-top: 2px solid var(--line);
}
.recon-table td {
  white-space: normal;
}
.recon-ok {
  color: var(--ok, var(--accent));
  font-weight: 700;
}
</style>
