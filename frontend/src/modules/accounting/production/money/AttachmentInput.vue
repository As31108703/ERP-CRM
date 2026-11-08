<script setup lang="ts">
import { ref, watch } from "vue";
import type { ApiError } from "../../../../api/client";
import type { AttachmentRef } from "../../../../api/types";
import { useWorkspaceStore } from "../../../../stores/workspace";
import { asApiError } from "../components/accountingApi";
import PlainError from "../components/PlainError.vue";
import { fileToBase64, MONEY_API } from "./moneyApi";

/**
 * 原始憑證（發票、收據的照片或 PDF）：手機上直接開相機拍照。選好檔案就上傳
 * （`POST /attachments {file_name, content_base64}` → `{result: <附件 id>}`），`v-model` 是附件 id 清單。
 * 檔案種類與大小由後端檢查，錯誤照登後端訊息。
 */
const props = withDefaults(defineProps<{ modelValue: string[]; saved?: AttachmentRef[]; disabled?: boolean }>(), { saved: () => [], disabled: false });
const emit = defineEmits<{ "update:modelValue": [ids: string[]] }>();

const store = useWorkspaceStore();
const uploaded = ref<{ id: string; file_name: string }[]>(props.saved.map((a) => ({ id: a.id, file_name: a.file_name })));
/** 換了一張單據（`saved` 改變）時，清單改成那張單據的附件。 */
watch(
  () => props.saved,
  (list) => (uploaded.value = list.map((a) => ({ id: a.id, file_name: a.file_name }))),
);
const uploading = ref(false);
const error = ref<ApiError | null>(null);
const input = ref<HTMLInputElement | null>(null);

async function onPick(e: Event): Promise<void> {
  const el = e.target as HTMLInputElement;
  const files = [...(el.files ?? [])];
  error.value = null;
  uploading.value = true;
  try {
    for (const file of files) {
      let content: string;
      try {
        content = await fileToBase64(file);
      } catch (err) {
        error.value = asApiError(err, "讀不到這個檔案，請重新選擇。");
        return;
      }
      const res = await store.run<{ result: string | null }>("POST", MONEY_API.attachments, { file_name: file.name, content_base64: content }, { localError: true });
      if (res === null || !res.result) {
        error.value = asApiError(store.lastError, store.error || "沒有上傳成功，請再試一次。");
        return;
      }
      const id = res.result;
      if (!uploaded.value.some((u) => u.id === id)) uploaded.value = [...uploaded.value, { id, file_name: file.name }];
      emit("update:modelValue", [...new Set([...props.modelValue, id])]);
    }
  } finally {
    uploading.value = false;
    if (input.value) input.value.value = "";
  }
}

function remove(id: string): void {
  uploaded.value = uploaded.value.filter((u) => u.id !== id);
  emit("update:modelValue", props.modelValue.filter((x) => x !== id));
}
</script>

<template>
  <div class="att money-form__wide" data-testid="attachment-input">
    <label class="field">
      <span class="field__label">發票或收據的照片（可拍照，也可選 PDF）</span>
      <input
        ref="input"
        type="file"
        accept="image/*,application/pdf"
        capture="environment"
        :disabled="disabled || uploading"
        data-testid="attachment-file"
        @change="onPick"
      />
    </label>
    <p v-if="uploading" class="ppage__meta" role="status">上傳中…</p>
    <PlainError :error="error" testid="attachment-error" />
    <ul v-if="uploaded.length" class="att__list" data-testid="attachment-list">
      <li v-for="u in uploaded" :key="u.id">
        {{ u.file_name }}
        <button v-if="!disabled" type="button" class="btn btn--sm btn--ghost" :data-testid="`attachment-remove-${u.id}`" @click="remove(u.id)">移除</button>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.att { display: grid; gap: 6px; }
.att__list { margin: 0; padding-left: 1.2em; display: grid; gap: 4px; }
</style>
