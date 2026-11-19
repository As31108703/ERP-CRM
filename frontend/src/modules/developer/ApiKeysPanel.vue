<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import type { DevApiKey, DevOptions, MutationResult } from "../../api/types";
import { useWorkspaceStore } from "../../stores/workspace";
import Dialog from "../../ui/Dialog.vue";
import { taipeiTime } from "../einvoice/production/api";
import { erpErrorMessage, staleAfter } from "../shared/production/errors";
import { DEV_API, fetchKeys, labelOf, listOf, maskedKey, revealed } from "./developerApi";
import SecretOnceDialog from "./SecretOnceDialog.vue";

/**
 * API 金鑰（`api_key.create`／`api_key.revoke`）。權限範圍的名稱與預設勾選來自後端的 `options.scopes`。
 * 建立後的原文（`reveal.key`）只放在這個元件的區域狀態，關閉對話框或離開頁面就清掉；
 * 清單只顯示前綴、`•••` 與末四碼。正式模式的金鑰綁定一個自家官網通路帳號：候選來自後端的
 * `options.channel_accounts`，只有一個時預先選好，不只一個時必選（沙盒沒有候選，不送這個欄位）。
 */
const props = defineProps<{ options: DevOptions; sandbox: boolean }>();
const store = useWorkspaceStore();

const keys = ref<DevApiKey[]>([]);
const loaded = ref(false);
const loadError = ref("");

async function load(): Promise<void> {
  loadError.value = "";
  try {
    keys.value = await fetchKeys();
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
}

// ---- 建立 ----
const formOpen = ref(false);
const name = ref("");
const scopes = ref<string[]>([]);
const ipText = ref("");
const hostsText = ref("");
const expiresOn = ref("");
const channelAccount = ref("");
const createError = ref("");
/** 剛建立的金鑰原文：只在這裡，關閉後清掉。 */
const secret = ref("");
/** 同一個請求重送（`replayed`）時沒有原文。 */
const replayedNotice = ref("");

const accounts = computed(() => props.options.channel_accounts ?? []);
const canSubmit = computed(() => name.value.trim() !== "" && scopes.value.length > 0 && (accounts.value.length < 2 || channelAccount.value !== "") && !store.busy);

function openForm(): void {
  name.value = "";
  scopes.value = props.options.scopes.filter((s) => s.default).map((s) => s.value);
  ipText.value = "";
  hostsText.value = "";
  expiresOn.value = "";
  channelAccount.value = accounts.value.length === 1 ? accounts.value[0].id : "";
  createError.value = "";
  replayedNotice.value = "";
  formOpen.value = true;
}

function closeForm(): void {
  formOpen.value = false;
  createError.value = "";
}

async function create(): Promise<void> {
  if (!canSubmit.value) return;
  createError.value = "";
  const body: Record<string, unknown> = {
    name: name.value.trim(),
    scopes: [...scopes.value],
    ip_allowlist: listOf(ipText.value),
    return_url_hosts: listOf(hostsText.value),
  };
  // 到期日當天結束（臺灣時間）
  if (channelAccount.value) body.channel_account_id = channelAccount.value;
  if (expiresOn.value) body.expires_at = `${expiresOn.value}T23:59:59+08:00`;
  const res = await store.run<MutationResult>("POST", DEV_API.keys, body, { localError: true });
  if (res === null) {
    createError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  formOpen.value = false;
  secret.value = revealed(res, "key");
  if (!secret.value) replayedNotice.value = "金鑰只在第一次建立時顯示。這次是重送同一個請求，請到清單撤銷這把金鑰後重新建立。";
  await load();
}

function closeSecret(): void {
  secret.value = "";
}

// ---- 撤銷 ----
const confirming = ref<string | null>(null);
const rowError = ref<Record<string, string>>({});

async function revoke(key: DevApiKey): Promise<void> {
  if (store.busy) return;
  rowError.value = { ...rowError.value, [key.id]: "" };
  const res = await store.run("POST", DEV_API.keyRevoke(key.id), {}, { localError: true });
  if (res === null) {
    const err = store.lastError;
    rowError.value = { ...rowError.value, [key.id]: err ? erpErrorMessage(err) : store.error };
    // 被拒絕（例如另一個分頁已經撤銷）：清單可能過期，重新讀取一次
    if (staleAfter(err)) {
      confirming.value = null;
      await load();
    }
    return;
  }
  confirming.value = null;
  await load();
}

const scopeLabel = (value: string) => labelOf(props.options.scopes, value);
const accountName = (id: string | null) => (id ? accounts.value.find((a) => a.id === id)?.display_name ?? "" : "");

onMounted(() => void load());
// 離開頁面或收起「進階」時，原文一併清掉
onBeforeUnmount(() => {
  secret.value = "";
});
</script>

<template>
  <section class="ppage__section" data-testid="dev-keys">
    <div class="ppage__section-head">
      <h2 class="ppage__section-title">API 金鑰</h2>
      <button type="button" class="btn btn--primary btn--sm" :disabled="store.busy" data-testid="key-new" @click="openForm">建立金鑰</button>
    </div>
    <p class="ppage__lead">
      官網用這把金鑰呼叫開放 API。{{ sandbox ? "沙盒的金鑰以 erp_test_ 開頭，只能連到這個模擬工作區。" : "正式的金鑰以 erp_live_ 開頭，會建立真的訂單。" }}金鑰只在建立當下顯示一次。
    </p>
    <p v-if="replayedNotice" class="erp-void" role="status" data-testid="key-replayed">{{ replayedNotice }}</p>
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
    <p v-else-if="!keys.length" class="ppage__empty">還沒有任何金鑰。</p>
    <ul v-else class="ppage__list">
      <li v-for="k in keys" :key="k.id" class="ppage__row" :data-testid="`key-${k.id}`">
        <div class="ppage__main">
          <span class="ppage__name">{{ k.name }}</span>
          <code class="dev-key">{{ maskedKey(k) }}</code>
          <span class="ppage__meta">權限：{{ k.scopes.map(scopeLabel).join("、") }}</span>
          <span v-if="accountName(k.channel_account_id)" class="ppage__meta" data-testid="key-account">官網：{{ accountName(k.channel_account_id) }}</span>
          <span class="ppage__meta">
            最後使用：{{ k.last_used_at ? taipeiTime(k.last_used_at) : "還沒使用過" }}
            <template v-if="k.expires_at">・到期：{{ taipeiTime(k.expires_at) }}</template>
            <template v-if="k.ip_allowlist.length">・限定 IP：{{ k.ip_allowlist.join("、") }}</template>
          </span>
          <span v-if="k.revoked_at" class="ppage__meta" data-testid="key-revoked">已於 {{ taipeiTime(k.revoked_at) }} 撤銷</span>
        </div>
        <div v-if="!k.revoked_at" class="ppage__actions">
          <template v-if="confirming === k.id">
            <span class="ppage__meta">撤銷後官網用這把金鑰的請求會立刻失敗。</span>
            <button type="button" class="btn btn--sm btn--danger" :disabled="store.busy" :data-testid="`key-revoke-confirm-${k.id}`" @click="revoke(k)">確定撤銷</button>
            <button type="button" class="btn btn--sm" @click="confirming = null">取消</button>
          </template>
          <button v-else type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`key-revoke-${k.id}`" @click="confirming = k.id">撤銷</button>
        </div>
        <p v-if="rowError[k.id]" class="ppage__error" role="alert">{{ rowError[k.id] }}</p>
      </li>
    </ul>

    <Dialog :open="formOpen" title="建立 API 金鑰" code="KEY" @close="closeForm">
      <form class="ppage__form" novalidate data-testid="key-create-form" @submit.prevent="create">
        <label class="field">
          <span class="field__label">名稱（例如「官網」）</span>
          <input v-model="name" type="text" maxlength="100" required data-testid="key-name" />
        </label>
        <label v-if="accounts.length" class="field">
          <span class="field__label">給哪一個官網用{{ accounts.length > 1 ? " *" : "" }}</span>
          <select v-model="channelAccount" data-testid="key-account-select">
            <option v-if="accounts.length > 1" value="">（請選擇）</option>
            <option v-for="a in accounts" :key="a.id" :value="a.id">{{ a.display_name }}</option>
          </select>
          <span class="field__hint">官網用這把金鑰送進來的訂單，會記在這個通路帳號。</span>
        </label>
        <fieldset class="ppage__checks dev-checks">
          <legend>這把金鑰可以做什麼</legend>
          <label v-for="s in options.scopes" :key="s.value" class="ppage__check">
            <input v-model="scopes" type="checkbox" :value="s.value" :data-testid="`key-scope-${s.value}`" />
            {{ s.label }}
          </label>
        </fieldset>
        <p v-if="!options.scopes.length" class="ppage__meta">讀不到權限範圍，請重新整理頁面。</p>
        <label class="field">
          <span class="field__label">只允許這些 IP 呼叫（選填，一行一個，可寫網段）</span>
          <textarea v-model="ipText" rows="2" data-testid="key-ip" />
        </label>
        <label class="field">
          <span class="field__label">到期日（選填，不填就不會到期）</span>
          <input v-model="expiresOn" type="date" data-testid="key-expires" />
        </label>
        <label class="field">
          <span class="field__label">超商選店後導回的網域（選填，一行一個，例如 shop.example.com）</span>
          <textarea v-model="hostsText" rows="2" data-testid="key-hosts" />
        </label>
        <p v-if="createError" class="ppage__error" role="alert" data-testid="key-create-error">{{ createError }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="!canSubmit" data-testid="key-create-submit">建立</button>
          <button type="button" class="btn" data-testid="key-create-cancel" @click="closeForm">取消</button>
        </div>
      </form>
    </Dialog>

    <SecretOnceDialog
      :secret="secret"
      title="新的 API 金鑰"
      lead="請現在複製並交給官網工程師保存。這是唯一一次顯示，關閉後只看得到末四碼；遺失時請撤銷後重新建立。"
      @close="closeSecret"
    />
  </section>
</template>

<style scoped src="../company/prod.css"></style>
<style scoped>
.dev-key {
  font-family: var(--font-mono);
  overflow-wrap: anywhere;
}
.dev-checks {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
}
</style>
