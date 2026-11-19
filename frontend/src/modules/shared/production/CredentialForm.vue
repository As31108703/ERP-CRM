<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref } from "vue";
import { ApiError } from "../../../api/client";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "./errors";

/**
 * 重新輸入 API 憑證（通路帳號與物流帳號共用，`PUT …/credentials {values}`）。欄位、名稱與「去哪裡找」
 * 全部來自後端（`credential_fields`）；每一欄都是密碼欄，要每一欄都填才能送出。
 * - 送出前就清空輸入（值不留在畫面上，也不經 store 的未確認操作）；元件卸載時再清一次；
 * - 結果不明（網路中斷、5xx）時請使用者重新輸入每一欄再送一次；
 * - 成功後通知父元件（`saved`）重新讀取，畫面只顯示後端的「已設定（末四碼）」。
 */
const props = defineProps<{
  fields: { name: string; label: string; hint?: string | null }[];
  url: string;
  /** `data-testid` 的前綴，例如 `channel-cred`。 */
  testid: string;
}>();
const emit = defineEmits<{ saved: []; cancel: [] }>();
const store = useWorkspaceStore();

const values = reactive<Record<string, string>>({});
const error = ref("");
const retype = ref(false);
const canSave = computed(() => !store.busy && props.fields.length > 0 && props.fields.every((f) => (values[f.name] ?? "").trim() !== ""));

function clear(): void {
  for (const k of Object.keys(values)) values[k] = "";
}

async function save(): Promise<void> {
  if (!canSave.value) return;
  error.value = "";
  retype.value = false;
  const body = { values: Object.fromEntries(props.fields.map((f) => [f.name, values[f.name] ?? ""])) };
  // 送出前就清空：值不留在畫面上
  clear();
  const res = await store.run("PUT", props.url, body, { localError: true });
  if (res === null) {
    const err = store.lastError;
    error.value = err ? erpErrorMessage(err) : store.error;
    retype.value = err !== null && (!(err instanceof ApiError) || err.status === 0 || err.status >= 500);
    return;
  }
  emit("saved");
}

function cancel(): void {
  clear();
  emit("cancel");
}

onBeforeUnmount(clear);
</script>

<template>
  <form class="ppage__form cred-form" novalidate autocomplete="off" :data-testid="`${testid}-form`" @submit.prevent="save">
    <label v-for="f in fields" :key="f.name" class="field">
      <span class="field__label">{{ f.label }}（重新輸入才會更新）</span>
      <input v-model="values[f.name]" type="password" maxlength="200" autocomplete="new-password" spellcheck="false" :data-testid="`${testid}-${f.name}`" />
      <span v-if="f.hint" class="field__hint">去哪裡找：{{ f.hint }}</span>
    </label>
    <p v-if="error" class="ppage__error" role="alert" :data-testid="`${testid}-error`">{{ error }}</p>
    <p v-if="retype" class="ppage__error" role="alert" :data-testid="`${testid}-retype`">憑證沒有確定存好，請重新輸入每一欄再儲存一次。</p>
    <div class="ppage__actions">
      <button type="submit" class="btn btn--primary btn--sm" :disabled="!canSave" :data-testid="`${testid}-save`">儲存憑證</button>
      <button type="button" class="btn btn--sm" :data-testid="`${testid}-cancel`" @click="cancel">取消</button>
    </div>
  </form>
</template>

<style scoped>
.cred-form {
  max-width: 560px;
  min-width: 0;
}
.cred-form input {
  max-width: 100%;
}
</style>
