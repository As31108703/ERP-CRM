<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import type { DevOptions, DevWebhook, MutationResult } from "../../api/types";
import { useWorkspaceStore } from "../../stores/workspace";
import Dialog from "../../ui/Dialog.vue";
import { taipeiTime } from "../einvoice/production/api";
import { erpErrorMessage, staleAfter } from "../shared/production/errors";
import { DEV_API, fetchWebhooks, labelOf, revealed, type WebhookVerb } from "./developerApi";
import SecretOnceDialog from "./SecretOnceDialog.vue";

/**
 * webhook 端點（`webhook_endpoint.*`）：新增（網址與事件）、傳送測試事件、輪換密鑰、停用與重新啟用。
 * 事件名稱來自後端的 `options.webhook_events`；狀態名稱與停用原因照後端的 `status_label`、`disabled_reason`；
 * 每個端點能按哪些按鈕照後端的 `actions`，輪換前的說明是後端的 `options.rotation_note`。
 * 動作被拒絕（4xx，例如排程已經自動停用了端點）時重新讀取一次並保留錯誤訊息。
 * 新增與輪換回應的密鑰（`reveal.secret`）只放在這個元件的區域狀態，關閉對話框或離開頁面就清掉。
 * 送出測試事件、重新啟用之後通知父元件重新讀取投遞紀錄（`changed`）。
 */
const props = defineProps<{ options: DevOptions; sandbox: boolean }>();
const emit = defineEmits<{ changed: [] }>();
const store = useWorkspaceStore();

const endpoints = ref<DevWebhook[]>([]);
const loaded = ref(false);
const loadError = ref("");

async function load(): Promise<void> {
  loadError.value = "";
  try {
    endpoints.value = await fetchWebhooks();
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
}

/** 只回一次的密鑰：只在這裡，關閉後清掉。 */
const secret = ref("");
const secretTitle = ref("");
const replayedNotice = ref("");

function takeSecret(res: MutationResult, title: string): void {
  secret.value = revealed(res, "secret");
  secretTitle.value = title;
  replayedNotice.value = secret.value ? "" : "密鑰只在第一次產生時顯示。這次是重送同一個請求，需要的話請再輪換一次密鑰。";
}

function closeSecret(): void {
  secret.value = "";
}

const failMessage = () => (store.lastError ? erpErrorMessage(store.lastError) : store.error);

// ---- 新增 ----
const formOpen = ref(false);
const url = ref("");
const events = ref<string[]>([]);
const createError = ref("");
const canSubmit = computed(() => url.value.trim() !== "" && events.value.length > 0 && !store.busy);

function openForm(): void {
  url.value = "";
  events.value = [];
  createError.value = "";
  formOpen.value = true;
}

async function create(): Promise<void> {
  if (!canSubmit.value) return;
  createError.value = "";
  const res = await store.run<MutationResult>("POST", DEV_API.webhooks, { url: url.value.trim(), events: [...events.value] }, { localError: true });
  if (res === null) {
    createError.value = failMessage();
    return;
  }
  formOpen.value = false;
  takeSecret(res, "webhook 簽章密鑰");
  await load();
}

// ---- 每個端點的動作 ----
const rotating = ref<string | null>(null);
const rowError = ref<Record<string, string>>({});
const rowNotice = ref<Record<string, string>>({});

async function act(ep: DevWebhook, verb: WebhookVerb): Promise<void> {
  if (store.busy) return;
  rowError.value = { ...rowError.value, [ep.id]: "" };
  rowNotice.value = { ...rowNotice.value, [ep.id]: "" };
  const res = await store.run<MutationResult>("POST", DEV_API.webhookVerb(ep.id, verb), {}, { localError: true });
  if (res === null) {
    rowError.value = { ...rowError.value, [ep.id]: failMessage() };
    if (staleAfter(store.lastError)) {
      rotating.value = null;
      await load();
    }
    return;
  }
  if (verb === "rotate-secret") {
    rotating.value = null;
    takeSecret(res, "新的 webhook 簽章密鑰");
  }
  if (verb === "test") rowNotice.value = { ...rowNotice.value, [ep.id]: "已送出測試事件（ping），結果見下方的投遞紀錄。" };
  await load();
  emit("changed");
}

const eventLabel = (value: string) => labelOf(props.options.webhook_events, value);

onMounted(() => void load());
onBeforeUnmount(() => {
  secret.value = "";
});
</script>

<template>
  <section class="ppage__section" data-testid="dev-webhooks">
    <div class="ppage__section-head">
      <h2 class="ppage__section-title">Webhook 端點</h2>
      <button type="button" class="btn btn--primary btn--sm" :disabled="store.busy" data-testid="webhook-new" @click="openForm">新增端點</button>
    </div>
    <p class="ppage__lead">
      訂單成立、出貨、開立發票等事件發生時，系統把通知送到官網的這個網址，並附上簽章。{{ sandbox ? "沙盒可以用 http 網址測試。" : "正式環境只接受 https 網址。" }}
    </p>
    <p v-if="replayedNotice" class="erp-void" role="status" data-testid="webhook-replayed">{{ replayedNotice }}</p>
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
    <p v-else-if="!endpoints.length" class="ppage__empty">還沒有設定任何端點。</p>
    <ul v-else class="ppage__list">
      <li v-for="ep in endpoints" :key="ep.id" class="ppage__row dev-ep" :data-testid="`webhook-${ep.id}`">
        <div class="ppage__main">
          <span class="ppage__name dev-url">{{ ep.url }}</span>
          <span class="ppage__meta">事件：{{ ep.events.map(eventLabel).join("、") }}</span>
          <span class="ppage__meta">狀態：{{ ep.status_label }}</span>
          <span v-if="ep.disabled_reason" class="ppage__meta dev-warn" data-testid="webhook-disabled-reason">原因：{{ ep.disabled_reason }}</span>
          <span v-else-if="ep.consecutive_failure_since" class="ppage__meta dev-warn">從 {{ taipeiTime(ep.consecutive_failure_since) }} 起一直送不到，持續送不到會自動停用。</span>
          <span v-if="ep.previous_expires_at" class="ppage__meta">舊密鑰到 {{ taipeiTime(ep.previous_expires_at) }} 前仍有效。</span>
        </div>
        <div class="ppage__actions">
          <button v-if="ep.actions.test" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`webhook-test-${ep.id}`" @click="act(ep, 'test')">傳送測試事件</button>
          <button v-if="ep.actions.rotate_secret" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`webhook-rotate-${ep.id}`" @click="rotating = rotating === ep.id ? null : ep.id">輪換密鑰</button>
          <button v-if="ep.actions.disable" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`webhook-disable-${ep.id}`" @click="act(ep, 'disable')">停用</button>
          <button v-if="ep.actions.enable" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`webhook-enable-${ep.id}`" @click="act(ep, 'enable')">重新啟用</button>
        </div>
        <div v-if="rotating === ep.id && ep.actions.rotate_secret" class="erp-void dev-rotate" role="status" :data-testid="`webhook-rotate-explain-${ep.id}`">
          <span>{{ options.rotation_note || "輪換後會產生新的密鑰，請盡快把官網換成新的密鑰。" }}</span>
          <div class="ppage__actions">
            <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" :data-testid="`webhook-rotate-confirm-${ep.id}`" @click="act(ep, 'rotate-secret')">產生新密鑰</button>
            <button type="button" class="btn btn--sm" @click="rotating = null">取消</button>
          </div>
        </div>
        <p v-if="rowNotice[ep.id]" class="ppage__ok" role="status">{{ rowNotice[ep.id] }}</p>
        <p v-if="rowError[ep.id]" class="ppage__error" role="alert" :data-testid="`webhook-error-${ep.id}`">{{ rowError[ep.id] }}</p>
      </li>
    </ul>

    <Dialog :open="formOpen" title="新增 webhook 端點" code="HOOK" @close="formOpen = false">
      <form class="ppage__form" novalidate data-testid="webhook-create-form" @submit.prevent="create">
        <label class="field">
          <span class="field__label">官網接收通知的網址</span>
          <input v-model="url" type="url" inputmode="url" placeholder="https://shop.example.com/erp-webhook" data-testid="webhook-url" />
        </label>
        <fieldset class="ppage__checks dev-checks">
          <legend>要收哪些事件</legend>
          <label v-for="e in options.webhook_events" :key="e.value" class="ppage__check">
            <input v-model="events" type="checkbox" :value="e.value" :data-testid="`webhook-event-${e.value}`" />
            {{ e.label }}
          </label>
        </fieldset>
        <p v-if="!options.webhook_events.length" class="ppage__meta">讀不到事件清單，請重新整理頁面。</p>
        <p v-if="createError" class="ppage__error" role="alert" data-testid="webhook-create-error">{{ createError }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="!canSubmit" data-testid="webhook-create-submit">新增</button>
          <button type="button" class="btn" @click="formOpen = false">取消</button>
        </div>
      </form>
    </Dialog>

    <SecretOnceDialog
      :secret="secret"
      :title="secretTitle"
      lead="官網用這個密鑰驗證通知的簽章（Erp-Signature）。這是唯一一次顯示，關閉後就看不到；遺失時請輪換密鑰。"
      @close="closeSecret"
    />
  </section>
</template>

<style scoped src="../company/prod.css"></style>
<style scoped>
.dev-url {
  font-family: var(--font-mono);
}
.dev-warn {
  color: var(--warn, var(--danger));
}
.dev-rotate {
  flex-basis: 100%;
}
.dev-checks {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
}
</style>
