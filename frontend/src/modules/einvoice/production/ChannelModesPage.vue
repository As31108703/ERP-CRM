<script setup lang="ts">
import { onMounted, ref } from "vue";
import type { EinvChannelMode } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { EINV_API, fetchChannelModes, mutationWarnings, taipeiTime } from "./api";
import "./einvoice.css";

/**
 * 通路發票模式（§5.8）：每個通路帳號一列，現在由誰開發票（後端的 `issuer_label`／`responsibility_label`）、
 * 目前的模式與已排定的變更。選項與名稱照後端的 `options[].label`；改變時說明「從 {生效時間} 之後成立的訂單
 * 適用，之前的不受影響」。生效時間不填就是現在；送出 `einvoice.channel_mode.update`，提醒照登。
 * 只有一種模式、或沒有權限的通路不顯示修改（後端的 `actions.update`）。
 * 有已排定的變更時，選項預設停在排定的模式；改選目前的模式就是取消那次排定：以同一個生效時間設定目前的模式
 * （後端以同一生效時間最後設定的為準，T9 修正回合 M-3）。
 */
const store = useWorkspaceStore();

const items = ref<EinvChannelMode[]>([]);
const loaded = ref(false);
const loadError = ref("");
/** 每個通路帳號正在編輯的選擇與生效時間。 */
const drafts = ref<Record<string, { mode: string; effective: string }>>({});
const errors = ref<Record<string, string>>({});
const notices = ref<Record<string, string[]>>({});

async function load(): Promise<void> {
  loadError.value = "";
  try {
    items.value = await fetchChannelModes();
    drafts.value = Object.fromEntries(items.value.map((c) => [c.channel_account_id, { mode: c.upcoming?.mode ?? c.mode, effective: "" }]));
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
}

/** 選的模式和排定之後的模式不同（沒有排定時就是目前的模式）。 */
const changed = (c: EinvChannelMode): boolean => {
  const d = drafts.value[c.channel_account_id];
  return Boolean(d && d.mode && d.mode !== (c.upcoming?.mode ?? c.mode));
};
/** 改回目前的模式：取消已排定的變更。 */
const cancelling = (c: EinvChannelMode): boolean => Boolean(c.upcoming && changed(c) && drafts.value[c.channel_account_id]?.mode === c.mode);

/** 生效時間的白話：沒填是現在（臺灣時間）；`datetime-local` 的值視為臺灣時間。 */
function effectiveText(value: string): string {
  if (!value) return taipeiTime(new Date().toISOString());
  return value.replace("T", " ");
}

async function save(c: EinvChannelMode): Promise<void> {
  const d = drafts.value[c.channel_account_id];
  if (!d || !changed(c) || store.busy) return;
  const id = c.channel_account_id;
  errors.value = { ...errors.value, [id]: "" };
  notices.value = { ...notices.value, [id]: [] };
  const cancel = cancelling(c) && c.upcoming ? c.upcoming : null;
  const body: Record<string, string> = { channel_account_id: id, invoice_mode: d.mode };
  if (cancel) body.effective_from = cancel.effective_from;
  else if (d.effective) body.effective_from = d.effective;
  const res = await store.run("POST", EINV_API.channelModes, body, { localError: true });
  if (res === null) {
    errors.value = { ...errors.value, [id]: store.lastError ? erpErrorMessage(store.lastError) : store.error };
    return;
  }
  const saved = cancel ? `已取消 ${taipeiTime(cancel.effective_from)} 起的排定變更。` : `已設定：從 ${effectiveText(d.effective)} 之後成立的訂單適用。`;
  await load();
  notices.value = { ...notices.value, [id]: [saved, ...mutationWarnings(res)] };
}

onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-einv-channel-modes">
    <PageHead code="EIV" title="通路發票模式" lead="每個銷售通路的發票由誰開。例如申請了蝦皮的代收轉付，蝦皮會開發票給買家，你每月開一張給蝦皮。" />
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="modes-load-error">{{ loadError }}</p>
    <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
    <p v-else-if="!items.length" class="ppage__empty" data-testid="modes-empty">還沒有連接任何通路帳號。</p>

    <section v-for="c in items" :key="c.channel_account_id" class="ppage__section" :data-testid="`mode-${c.channel_account_id}`">
      <div class="ppage__section-head">
        <h2 class="ppage__section-title">{{ c.name }}</h2>
        <span class="einv-badge">{{ c.kind_label }}</span>
      </div>
      <dl class="einv-dl">
        <dt>現在的模式</dt>
        <dd data-testid="mode-current">{{ c.mode_label }}</dd>
        <dt>發票由誰開</dt>
        <dd>{{ c.issuer_label ?? c.responsibility_label }}</dd>
        <template v-if="c.upcoming">
          <dt>已排定</dt>
          <dd data-testid="mode-upcoming">{{ taipeiTime(c.upcoming.effective_from) }} 起改為「{{ c.upcoming.mode_label }}」</dd>
        </template>
      </dl>

      <form v-if="c.actions.update && drafts[c.channel_account_id]" class="einv-mode-form" novalidate @submit.prevent="save(c)">
        <fieldset class="ppage__checks">
          <legend>這個通路的發票怎麼開？</legend>
          <label v-for="o in c.options" :key="o.mode" class="ppage__check">
            <input v-model="drafts[c.channel_account_id].mode" type="radio" :name="`mode-${c.channel_account_id}`" :value="o.mode" :data-testid="`mode-option-${o.mode}`" />
            {{ o.label }}
          </label>
        </fieldset>
        <template v-if="cancelling(c) && c.upcoming">
          <p class="erp-void" role="status" data-testid="mode-cancel-explain">取消 {{ taipeiTime(c.upcoming.effective_from) }} 起改為「{{ c.upcoming.mode_label }}」的排定，維持「{{ c.mode_label }}」。</p>
          <div class="ppage__actions"><button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="mode-save">取消排定的變更</button></div>
        </template>
        <template v-else-if="changed(c)">
          <label class="field">
            <span class="field__label">從什麼時候開始（不填就是現在）</span>
            <input v-model="drafts[c.channel_account_id].effective" type="datetime-local" data-testid="mode-effective" />
          </label>
          <p class="erp-void" role="status" data-testid="mode-explain">從 {{ effectiveText(drafts[c.channel_account_id].effective) }} 之後成立的訂單適用，之前的不受影響。</p>
          <div class="ppage__actions"><button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="mode-save">儲存</button></div>
        </template>
      </form>

      <details v-if="c.history.length" class="einv-history">
        <summary>變更紀錄</summary>
        <ul class="ppage__list">
          <li v-for="(h, i) in c.history" :key="i" class="ppage__row">
            <span>{{ taipeiTime(h.effective_from) }} 起：{{ h.mode_label }}<template v-if="h.pending">（還沒生效）</template><template v-if="h.set_by_name">・{{ h.set_by_name }}</template></span>
          </li>
        </ul>
      </details>

      <p v-for="n in notices[c.channel_account_id] ?? []" :key="n" class="ppage__ok" role="status" data-testid="mode-notice">{{ n }}</p>
      <p v-if="errors[c.channel_account_id]" class="ppage__error" role="alert" data-testid="mode-error">{{ errors[c.channel_account_id] }}</p>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.einv-mode-form {
  display: grid;
  gap: 8px;
  max-width: 640px;
}
.einv-history summary {
  cursor: pointer;
}
</style>
