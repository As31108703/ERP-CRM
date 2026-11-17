<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccAction, PayoutLineOut, PayoutOut, ReportColumn } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { asApiError } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";
import { fetchPayout, RECON_API } from "./components/reconApi";
import { yuan } from "./components/voucherApi";
import "./money/money.css";

/**
 * 一份撥款資料的對帳：分頁（完全相符、金額不同、找不到訂單）的名稱與筆數來自後端 `tabs`，每列的原因是後端的
 * `explanation`。扣款的平台原始欄位名稱（`raw_name`）與提醒（`warnings`，例如「請確認」）照登。
 * 金額不同、找不到訂單的列，選項來自該列的 `resolution_options`；確認時送出選好的。
 * 按鈕只照後端的 `next_action`／`secondary_actions`（`confirm`、`redo`）。
 */
const route = useRoute();
const store = useWorkspaceStore();
const id = computed(() => String(route.params.id ?? ""));

const data = shallowRef<PayoutOut | null>(null);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
const tab = ref("");
const resolutions = ref<Record<number, string>>({});
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  loadError.value = null;
  try {
    const out = await fetchPayout(id.value);
    if (mine !== seq) return;
    data.value = out;
    if (!out.tabs.some((t) => t.key === tab.value)) tab.value = out.tabs[0]?.key ?? "";
  } catch (err) {
    if (mine === seq) loadError.value = asApiError(err, "讀不到這份撥款資料，請稍後再試。");
  }
}

const columns = computed<ReportColumn[]>(() => data.value?.columns ?? []);
const shown = computed(() => (data.value?.lines ?? []).filter((l) => l.match === tab.value));
const KNOWN = new Set(["confirm", "redo"]);
const actions = computed<AccAction[]>(() => {
  const d = data.value;
  if (!d) return [];
  const list = [...(d.next_action ? [d.next_action] : []), ...(d.secondary_actions ?? []).filter((a) => a.verb !== d.next_action?.verb)];
  return list.filter((a) => KNOWN.has(a.verb));
});

function cell(l: PayoutLineOut, c: ReportColumn): string {
  const v = l.cells?.[c.key];
  if (v === null || v === undefined) return "";
  return c.numeric && typeof v === "number" ? yuan(v) : String(v);
}

function setResolution(seqNo: number, value: string): void {
  const next = { ...resolutions.value };
  if (value) next[seqNo] = value;
  else delete next[seqNo];
  resolutions.value = next;
}

async function run(a: AccAction): Promise<void> {
  const d = data.value;
  if (!d || store.busy) return;
  error.value = null;
  notice.value = "";
  const body =
    a.verb === "confirm"
      ? { resolutions: Object.entries(resolutions.value).map(([line_seq, as]) => ({ line_seq: Number(line_seq), as })).sort((x, y) => x.line_seq - y.line_seq) }
      : {};
  const res = await store.run("POST", RECON_API.payoutVerb(d.statement.id, a.verb), body, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有成功，請再試一次。");
    return;
  }
  notice.value = `已完成：${a.label}。`;
  resolutions.value = {};
  await load();
}

watch(id, () => {
  resolutions.value = {};
  void load();
});
onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-payout">
    <PageHead code="PO" title="撥款對帳" lead="每一列都對到出貨時記的應收；金額不同或找不到訂單的，看說明決定怎麼處理再確認。">
      <RouterLink to="/erp/accounting/payouts" class="btn">回撥款清單</RouterLink>
    </PageHead>
    <PlainError :error="loadError" testid="payout-load-error" />
    <LoadingNote v-if="!data && !loadError" testid="payout-loading" />

    <template v-if="data">
      <section class="ppage__section">
        <dl class="money-dl" data-testid="payout-head">
          <dt>通路</dt>
          <dd>{{ data.statement.channel_name }}</dd>
          <dt>{{ data.statement.kind_label }}</dt>
          <dd>{{ data.statement.statement_key }}</dd>
          <dt>期間</dt>
          <dd>{{ data.statement.period_from }} ～ {{ data.statement.period_to }}<template v-if="data.statement.payout_date"> · 撥款日 {{ data.statement.payout_date }}</template></dd>
          <dt>狀態</dt>
          <dd>{{ data.statement.status_label }}</dd>
          <template v-for="t in data.totals" :key="t.key">
            <dt>{{ t.label }}</dt>
            <dd><span class="num">{{ yuan(t.amount) }}</span> 元</dd>
          </template>
        </dl>
        <p v-if="data.clearing" class="money-note" data-testid="payout-clearing">
          {{ data.clearing.label }}：<span class="num">{{ yuan(data.clearing.balance) }}</span> 元。{{ data.clearing.explanation }}
        </p>
        <ul v-if="data.warnings?.length" class="ppage__list" data-testid="payout-warnings">
          <li v-for="w in data.warnings" :key="w.code" class="erp-void" role="status">{{ w.label }}</li>
        </ul>
        <p v-if="data.superseded_by" class="erp-void" role="status">
          這份撥款資料後來有新版本：<RouterLink :to="`/erp/accounting/payouts/${encodeURIComponent(data.superseded_by.id)}`" data-testid="payout-superseded">看新版本</RouterLink>
        </p>
      </section>

      <section class="ppage__section">
        <div class="payout-tabs" role="tablist">
          <button
            v-for="t in data.tabs"
            :key="t.key"
            type="button"
            role="tab"
            class="btn btn--sm"
            :class="{ 'btn--primary': tab === t.key }"
            :aria-selected="tab === t.key"
            :data-testid="`payout-tab-${t.key}`"
            @click="tab = t.key"
          >
            {{ t.label }}（{{ t.count }}）
          </button>
        </div>
        <p v-if="!shown.length" class="ppage__empty">這一類沒有資料。</p>
        <ul class="ppage__list" data-testid="payout-lines">
          <li v-for="l in shown" :key="l.line_seq" class="ppage__row payout-line" :data-testid="`payout-line-${l.line_seq}`">
            <div class="ppage__main">
              <span class="ppage__name">
                <template v-for="(c, ci) in columns" :key="c.key">
                  <template v-if="cell(l, c)">{{ ci ? " · " : "" }}{{ c.label }} <span :class="{ num: c.numeric }">{{ cell(l, c) }}</span></template>
                </template>
              </span>
              <span class="ppage__meta">{{ l.explanation }}</span>
              <ul v-if="l.fees.length" class="payout-fees">
                <li v-for="(f, fi) in l.fees" :key="fi" :data-testid="`payout-fee-${l.line_seq}-${fi}`">
                  {{ f.label }}<template v-if="f.raw_name">（平台寫的是「{{ f.raw_name }}」）</template>
                  <span class="num">{{ yuan(f.amount) }}</span> 元
                  <span v-for="w in f.warnings" :key="w.code" class="payout-flag" data-testid="payout-fee-flag">{{ w.label }}</span>
                </li>
              </ul>
            </div>
            <label v-if="l.resolution_options.length" class="field payout-resolve">
              <span class="field__label">怎麼處理</span>
              <select :value="resolutions[l.line_seq] ?? ''" :data-testid="`payout-resolve-${l.line_seq}`" @change="setResolution(l.line_seq, ($event.target as HTMLSelectElement).value)">
                <option value="">（請選擇）</option>
                <option v-for="o in l.resolution_options" :key="o.value" :value="o.value">{{ o.label }}</option>
              </select>
            </label>
          </li>
        </ul>
      </section>

      <section v-if="actions.length || notice || error" class="ppage__section">
        <p v-if="notice" class="ppage__ok" role="status">{{ notice }}</p>
        <PlainError :error="error" testid="payout-error" />
        <div class="ppage__actions">
          <template v-for="a in actions" :key="a.verb">
            <button type="button" class="btn" :class="{ 'btn--primary': a.verb === data.next_action?.verb }" :disabled="store.busy" :data-testid="`payout-action-${a.verb}`" @click="run(a)">{{ a.label }}</button>
          </template>
        </div>
        <p v-for="a in actions.filter((x) => x.hint)" :key="`hint-${a.verb}`" class="ppage__meta" :data-testid="`payout-hint-${a.verb}`">{{ a.hint }}</p>
      </section>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.payout-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.payout-line {
  flex-wrap: wrap;
}
.payout-fees {
  margin: 4px 0 0;
  padding-left: 1.2em;
  display: grid;
  gap: 2px;
  font-size: 0.9rem;
}
.payout-flag {
  display: inline-block;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: var(--radius-sm);
  font-size: 0.8rem;
  font-weight: 600;
  color: var(--warn, var(--danger));
  border: 1px solid currentColor;
}
.payout-resolve {
  min-width: 200px;
}
</style>
