<script setup lang="ts">
import { computed, ref } from "vue";
import { useWorkspaceStore } from "../../../stores/workspace";
import CredentialForm from "./CredentialForm.vue";
import { erpErrorMessage, staleAfter } from "./errors";

/**
 * 通路帳號與物流帳號的管理按鈕（通路卡片、出貨頁的物流帳號列共用）。哪些按鈕出現完全照後端的
 * `actions: {pause, resume, set_credentials}`（後端依角色能執行的命令與帳號狀態計算），前端不依狀態推論：
 * - 暫停、恢復：`POST …/pause|resume {}`，成功或被拒絕（4xx，例如狀態已經被別處改了）都通知父元件
 *   重新讀取（`changed`），錯誤訊息留著；
 * - 設定或更新憑證：展開 `CredentialForm`（欄位來自後端 `credential_fields`，送出前清空）。
 */
const props = defineProps<{
  actions: { pause: boolean; resume: boolean; set_credentials: boolean };
  pauseUrl: string;
  resumeUrl: string;
  credentialsUrl: string;
  fields: { name: string; label: string; hint?: string | null }[];
  /** 憑證已經設定過（按鈕寫「更新憑證」，否則「設定憑證」）。 */
  configured: boolean;
  /** 按鈕名稱，例如「暫停同步」「恢復同步」。 */
  pauseLabel: string;
  resumeLabel: string;
  /** `data-testid` 的前綴。 */
  testid: string;
}>();
const emit = defineEmits<{ changed: [] }>();
const store = useWorkspaceStore();

const error = ref("");
const notice = ref("");
const editing = ref(false);
const canCredentials = computed(() => props.actions.set_credentials && props.fields.length > 0);
const anything = computed(() => props.actions.pause || props.actions.resume || canCredentials.value);

async function transition(url: string, done: string): Promise<void> {
  if (store.busy) return;
  error.value = "";
  notice.value = "";
  const res = await store.run("POST", url, {}, { localError: true });
  if (res === null) {
    const err = store.lastError;
    error.value = err ? erpErrorMessage(err) : store.error;
    if (staleAfter(err)) emit("changed");
    return;
  }
  notice.value = done;
  emit("changed");
}

function saved(): void {
  editing.value = false;
  error.value = "";
  notice.value = "憑證已儲存。";
  emit("changed");
}
</script>

<template>
  <div v-if="anything || error || notice" class="acct-manage" :data-testid="`${testid}-manage`">
    <div class="ppage__actions acct-manage__buttons">
      <button v-if="actions.resume" type="button" class="btn btn--sm btn--primary" :disabled="store.busy" :data-testid="`${testid}-resume`" @click="transition(resumeUrl, `已${resumeLabel}。`)">{{ resumeLabel }}</button>
      <button v-if="actions.pause" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`${testid}-pause`" @click="transition(pauseUrl, `已${pauseLabel}。`)">{{ pauseLabel }}</button>
      <button v-if="canCredentials && !editing" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`${testid}-credentials`" @click="editing = true">{{ configured ? "更新憑證" : "設定憑證" }}</button>
    </div>
    <CredentialForm v-if="canCredentials && editing" :fields="fields" :url="credentialsUrl" :testid="`${testid}-cred`" @saved="saved" @cancel="editing = false" />
    <p v-if="notice" class="ppage__ok" role="status" :data-testid="`${testid}-notice`">{{ notice }}</p>
    <p v-if="error" class="ppage__error" role="alert" :data-testid="`${testid}-error`">{{ error }}</p>
  </div>
</template>

<style scoped>
.acct-manage {
  display: grid;
  gap: 6px;
  min-width: 0;
}
.acct-manage__buttons {
  flex-wrap: wrap;
}
</style>
