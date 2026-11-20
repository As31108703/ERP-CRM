<script setup lang="ts">
import { computed, nextTick, onMounted, ref, shallowRef, watch } from "vue";
import type { SupportGrant, SupportGrantsView } from "../../../api/types";
import { formatDateTime } from "../../../lib/format";
import { useWriteGuard } from "../../../lib/writeGuard";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import PageHead from "../../shared/PageHead.vue";
import { BILLING_API, fetchSupportGrants } from "../../billing/production/billingApi";

/**
 * 支援授權（`/company/support`，`support:grant`，只有老闆，雲端版）：允許平台支援人員在一段時間內
 * 唯讀查看公司資料。時長選項與說明句都由後端給（`{explain, hours_options, grants}`，R-29），
 * 可在「進階」裡指定一位平台人員（客服提供的人員編號，送出前先檢查格式）；目前與過去的授權可以撤銷
 * （兩段按鈕，換按鈕時焦點跟著移動）。
 * 唯讀期間仍可建立與撤銷（preflight R-30 允許清單）。
 */
const store = useWorkspaceStore();
const guard = useWriteGuard({ allowedWhenReadOnly: true });

const view = shallowRef<SupportGrantsView | null>(null);
const loadError = ref("");
const error = ref("");
const done = ref("");

async function load(): Promise<void> {
  loadError.value = "";
  try {
    view.value = await fetchSupportGrants();
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}
onMounted(load);

const hours = ref<number | null>(null);
const operatorId = ref("");
const operatorError = ref("");
/** 平台人員編號的格式（UUID）；只檢查格式，人員是否存在由後端判斷。 */
const OPERATOR_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
watch(view, (v) => {
  if (v && (hours.value === null || !v.hours_options.some((o) => o.value === hours.value))) hours.value = v.hours_options[0]?.value ?? null;
});
const selected = computed(() => view.value?.hours_options.find((o) => o.value === hours.value) ?? null);
const grants = computed(() => view.value?.grants ?? []);

async function create(): Promise<void> {
  if (hours.value === null || store.busy || guard.disabled.value) return;
  error.value = "";
  done.value = "";
  operatorError.value = "";
  const body: Record<string, unknown> = { hours: hours.value };
  const op = operatorId.value.trim();
  if (op && !OPERATOR_ID.test(op)) {
    operatorError.value = "人員編號的格式不對，請確認客服提供的編號（例如 0b6f0c1e-1111-4111-8111-111111111111）";
    return;
  }
  if (op) body.operator_id = op;
  const res = await store.run("POST", BILLING_API.supportGrants, body, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
  } else {
    done.value = "已建立授權，也寄了通知信給老闆。";
    operatorId.value = "";
  }
  await load();
}

const revoking = ref<number | null>(null);
const resultEl = ref<HTMLElement | null>(null);
/** 兩段撤銷按鈕的元素（依授權編號），換按鈕時把焦點移過去。 */
const revokeButtons = new Map<string, HTMLButtonElement>();
function bindButton(key: string) {
  return (el: unknown) => {
    if (el instanceof HTMLButtonElement) revokeButtons.set(key, el);
    else revokeButtons.delete(key);
  };
}
async function askRevoke(id: number | null, focusKey: string): Promise<void> {
  revoking.value = id;
  await nextTick();
  revokeButtons.get(focusKey)?.focus();
}
async function revoke(grant: SupportGrant): Promise<void> {
  if (store.busy || guard.disabled.value) return;
  error.value = "";
  done.value = "";
  const res = await store.run("POST", BILLING_API.supportRevoke(grant.id), {}, { localError: true });
  if (res === null) error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
  else done.value = `已撤銷授權 #${grant.id}，平台支援人員立刻不能再查看。`;
  revoking.value = null;
  await load();
  await nextTick();
  // 撤銷成功後這一列沒有按鈕了：焦點移到結果訊息
  (revokeButtons.get(`ask-${grant.id}`) ?? resultEl.value)?.focus();
}
</script>

<template>
  <div class="ppage" data-testid="page-support-grants">
    <PageHead code="COMPANY · SUPPORT" title="支援授權" lead="需要客服協助查看資料時，可以暫時允許平台支援人員唯讀查看公司資料。" />
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <div ref="resultEl" tabindex="-1" class="sgrant__result">
      <p v-if="error" class="ppage__error" role="alert" data-testid="support-error">{{ error }}</p>
      <p v-if="done" class="ppage__ok" role="status">{{ done }}</p>
    </div>

    <section v-if="view" class="ppage__section" data-testid="support-create">
      <h2 class="ppage__section-title">建立授權</h2>
      <fieldset class="ppage__checks">
        <legend>授權多久</legend>
        <label v-for="o in view.hours_options" :key="o.value" class="ppage__check" :data-testid="`support-hours-${o.value}`">
          <input v-model="hours" type="radio" name="support-hours" :value="o.value" />
          <span>{{ o.label }}</span>
        </label>
      </fieldset>
      <p class="sgrant__explain" data-testid="support-explain">{{ selected?.explain ?? view.explain }}</p>
      <details class="sgrant__advanced" data-testid="support-advanced">
        <summary>進階：只允許特定支援人員</summary>
        <label class="field">
          <span class="field__label">平台人員編號（選填）</span>
          <input
            v-model="operatorId"
            type="text"
            maxlength="64"
            autocomplete="off"
            spellcheck="false"
            :aria-invalid="operatorError ? 'true' : undefined"
            aria-describedby="support-operator-hint"
            data-testid="support-operator"
            @input="operatorError = ''"
          />
          <span id="support-operator-hint" class="field__hint">客服提供人員編號時才填；不填則由值班的支援人員協助。</span>
        </label>
        <p v-if="operatorError" class="ppage__error" role="alert" data-testid="support-operator-error">{{ operatorError }}</p>
      </details>
      <div class="ppage__actions">
        <button
          type="button"
          class="btn btn--primary"
          :disabled="hours === null || store.busy || guard.disabled.value"
          :title="guard.reason.value ?? undefined"
          data-testid="support-submit"
          @click="create"
        >
          {{ store.busy ? "處理中…" : "允許平台支援人員查看" }}
        </button>
      </div>
    </section>

    <section v-if="view" class="ppage__section" data-testid="support-grants">
      <h2 class="ppage__section-title">目前與過去的授權</h2>
      <p v-if="grants.length === 0" class="ppage__empty">還沒有建立過授權。</p>
      <ul v-else class="ppage__list">
        <li v-for="g in grants" :key="g.id" class="ppage__row" :data-testid="`support-grant-${g.id}`">
          <div class="ppage__main">
            <span class="ppage__name">授權 #{{ g.id }}・{{ g.hours }} 小時</span>
            <span class="ppage__meta">
              {{ formatDateTime(g.starts_at) }} 到 {{ formatDateTime(g.expires_at) }}・{{ g.operator_name ? `指定 ${g.operator_name}` : "不指定人員" }}
            </span>
          </div>
          <span class="badge" :class="{ 'badge--ok': g.status === 'active', 'badge--muted': g.status !== 'active' }">{{ g.status_label }}</span>
          <div v-if="g.status === 'active'" class="ppage__actions">
            <button
              v-if="revoking !== g.id"
              :ref="bindButton(`ask-${g.id}`)"
              type="button"
              class="btn btn--sm btn--ghost"
              :disabled="store.busy || guard.disabled.value"
              :data-testid="`support-revoke-${g.id}`"
              @click="askRevoke(g.id, `confirm-${g.id}`)"
            >
              撤銷
            </button>
            <template v-else>
              <span class="ppage__meta">撤銷後立刻生效。</span>
              <button
                :ref="bindButton(`confirm-${g.id}`)"
                type="button"
                class="btn btn--sm btn--danger"
                :disabled="store.busy || guard.disabled.value"
                :data-testid="`support-revoke-confirm-${g.id}`"
                @click="revoke(g)"
              >
                確定撤銷
              </button>
              <button type="button" class="btn btn--sm btn--ghost" :data-testid="`support-revoke-cancel-${g.id}`" @click="askRevoke(null, `ask-${g.id}`)">先不要</button>
            </template>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.sgrant__result {
  display: grid;
  gap: 8px;
  outline: none;
}
.sgrant__result:empty {
  display: none;
}
.sgrant__advanced {
  display: grid;
  gap: 8px;
}
.sgrant__advanced summary {
  cursor: pointer;
  color: var(--ink-dim);
  min-height: 32px;
}
.sgrant__advanced[open] summary {
  margin-bottom: 8px;
}
.sgrant__explain {
  margin: 0;
  padding: 10px 12px;
  border-left: 3px solid var(--info);
  background: color-mix(in srgb, var(--info) 8%, transparent);
  line-height: 1.7;
}
</style>
