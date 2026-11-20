<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../../api/client";
import type { MigrationReconciliation } from "../../../api/types";
import { formatCents, formatTwd } from "../../../lib/twd";
import { useWorkspaceStore } from "../../../stores/workspace";
import StatusSignal from "../../../ui/StatusSignal.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { fetchReconciliation, MIGRATION_API } from "./migrationApi";

/**
 * 開帳核對（精靈第 10 步，`GET /api/v1/migration/reconciliation`）：
 * - 統制科目並排「明細合計」與「總帳統制科目」與差額，借貸合計；
 * - 各倉庫期初庫存的商品數、數量與金額（`value_total_minor` 是分，其餘金額是整數元）；
 * - 開帳日當天的應收、應付帳齡；
 * - `blockers`（紅，處理完才能按「下一步」）與 `warnings`（黃，只是提醒；寫入失敗的批次也在這裡）。
 * 句子都是後端寫好的，原樣顯示。會計啟用而開帳傳票還沒過帳時，可以在這裡過帳。
 */
/** `writable`／`reason`：後端的核對步驟是否可寫（過帳開帳傳票的權限）與不能時的說明。 */
const props = defineProps<{ accountingEnabled: boolean; completed: boolean; writable: boolean; reason: string | null }>();
const emit = defineEmits<{ next: []; changed: [] }>();

const store = useWorkspaceStore();
const data = shallowRef<MigrationReconciliation | null>(null);
const loadError = ref("");
const error = ref("");
const suspense = ref(false);
const offerSuspense = ref(false);

async function load(): Promise<void> {
  loadError.value = "";
  try {
    data.value = await fetchReconciliation();
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}
onMounted(() => void load());

const blockers = computed(() => data.value?.blockers ?? []);
const warnings = computed(() => data.value?.warnings ?? []);
const clean = computed(() => data.value !== null && blockers.value.length === 0);
const postShown = computed(() => props.accountingEnabled && !props.completed);

async function postOpening(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const res = await store.run("POST", MIGRATION_API.postOpening, suspense.value ? { suspense: true } : {}, { localError: true });
  if (res === null) {
    const err = store.lastError;
    error.value = err ? erpErrorMessage(err) : store.error;
    if (err instanceof ApiError && err.code === "opening_unbalanced") offerSuspense.value = true;
    return;
  }
  offerSuspense.value = false;
  suspense.value = false;
  emit("changed");
  await load();
}

defineExpose({ load });
</script>

<template>
  <section class="ppage__section mig-recon" data-testid="mig-reconcile" aria-labelledby="mig-recon-title">
    <div class="ppage__section-head">
      <h2 id="mig-recon-title" class="ppage__section-title">核對</h2>
      <button type="button" class="btn btn--ghost btn--sm" data-testid="mig-recon-reload" @click="load">重新核對</button>
    </div>
    <p class="ppage__lead">把系統算出來的明細合計和舊帳的總帳數字對一下。紅色的要先處理完，黃色的是提醒。</p>
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="mig-recon-load-error">{{ loadError }}</p>

    <template v-if="data">
      <ul v-if="blockers.length" class="mig-recon__msgs mig-recon__msgs--block" data-testid="mig-recon-blockers" role="alert">
        <li v-for="b in blockers" :key="b">{{ b }}</li>
      </ul>
      <ul v-if="warnings.length" class="mig-recon__msgs mig-recon__msgs--warn" data-testid="mig-recon-warnings">
        <li v-for="w in warnings" :key="w">{{ w }}</li>
      </ul>
      <p v-if="clean" class="ppage__ok" role="status" data-testid="mig-recon-clean">核對沒有問題，可以進行下一步。</p>

      <template v-if="data.controls.length">
        <h3>統制科目</h3>
        <ul class="mig-recon__cards" data-testid="mig-recon-controls">
          <li v-for="c in data.controls" :key="c.role" class="mig-recon__card" :class="{ 'is-bad': !c.ok }" :data-testid="`mig-recon-control-${c.role}`">
            <strong>{{ c.label }}</strong>
            <dl class="mig-recon__pair">
              <div><dt>明細合計</dt><dd class="num">{{ formatTwd(c.detail_total) }}</dd></div>
              <div><dt>總帳統制科目</dt><dd class="num">{{ formatTwd(c.ledger_amount) }}</dd></div>
              <div><dt>差額</dt><dd class="num">{{ formatTwd(c.diff) }}</dd></div>
            </dl>
          </li>
        </ul>
        <p class="ppage__meta" data-testid="mig-recon-totals">借方合計 {{ formatTwd(data.debit_total) }}、貸方合計 {{ formatTwd(data.credit_total) }}{{ data.balanced ? "，借貸平衡" : "" }}</p>
        <p class="ppage__meta" data-testid="mig-recon-trial-balance">
          <StatusSignal :tone="data.trial_balance_ok ? 'ok' : 'danger'" :label="data.trial_balance_ok ? '試算表平衡，統制科目與明細相符' : '試算表還沒平衡或統制科目與明細不符，請看上面紅色的事項'" />
        </p>
      </template>

      <template v-if="data.stock_summary.length">
        <h3>期初庫存</h3>
        <ul class="mig-recon__cards" data-testid="mig-recon-stock">
          <li v-for="s in data.stock_summary" :key="s.warehouse_code" class="mig-recon__card">
            <strong>{{ s.warehouse_code }}</strong>
            <dl class="mig-recon__pair">
              <div><dt>商品數</dt><dd class="num">{{ s.item_count }}</dd></div>
              <div><dt>數量</dt><dd class="num">{{ s.qty_total }}</dd></div>
              <div><dt>金額</dt><dd class="num">{{ formatCents(s.value_total_minor) }}</dd></div>
            </dl>
          </li>
        </ul>
      </template>

      <template v-for="side in ([['ar_aging', '應收帳齡（開帳日）'], ['ap_aging', '應付帳齡（開帳日）']] as const)" :key="side[0]">
        <template v-if="data[side[0]].length">
          <h3>{{ side[1] }}</h3>
          <dl class="mig-recon__pair mig-recon__aging" :data-testid="`mig-recon-${side[0]}`">
            <div v-for="a in data[side[0]]" :key="a.bucket"><dt>{{ a.label }}</dt><dd class="num">{{ formatTwd(a.amount) }}</dd></div>
          </dl>
        </template>
      </template>

      <div v-if="postShown" class="ppage__actions" data-testid="mig-recon-post">
        <label v-if="offerSuspense" class="ppage__check"><input v-model="suspense" type="checkbox" data-testid="mig-recon-suspense" /> 差額先記到「期初待確認」，之後請記帳士調整</label>
        <button type="button" class="btn" :disabled="store.busy || !writable" data-testid="mig-recon-post-btn" @click="postOpening">過帳開帳傳票</button>
        <RouterLink to="/erp/accounting/opening" class="btn btn--ghost btn--sm">打開期初餘額</RouterLink>
      </div>
      <p v-if="postShown && !writable && reason" class="ppage__meta" data-testid="mig-recon-post-reason">{{ reason }}</p>
      <p v-if="error" class="ppage__error" role="alert" data-testid="mig-recon-error">{{ error }}</p>
    </template>

    <div class="ppage__actions">
      <button type="button" class="btn btn--primary" :disabled="!clean" data-testid="mig-recon-next" @click="emit('next')">下一步</button>
      <span v-if="data && !clean" class="ppage__meta">紅色的事項處理完，按「重新核對」後才能進行下一步。</span>
    </div>
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.mig-recon__msgs {
  margin: 0;
  padding: 10px 12px 10px 28px;
  display: grid;
  gap: 4px;
  border-left: 3px solid;
}
.mig-recon__msgs--block {
  border-color: var(--danger);
  color: var(--danger);
}
.mig-recon__msgs--warn {
  border-color: var(--warn, var(--danger));
}
.mig-recon__cards {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 8px;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 240px), 1fr));
}
.mig-recon__card {
  display: grid;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  min-width: 0;
}
.mig-recon__card.is-bad {
  border-color: var(--danger);
}
.mig-recon__pair {
  display: grid;
  gap: 2px;
  margin: 0;
}
.mig-recon__pair div {
  display: flex;
  justify-content: space-between;
  gap: 8px;
}
.mig-recon__pair dt {
  color: var(--ink-dim);
}
.mig-recon__pair dd {
  margin: 0;
}
.mig-recon__aging {
  max-width: 420px;
}
</style>
