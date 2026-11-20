<script setup lang="ts">
import { ref } from "vue";
import { downloadFile } from "../../../lib/download";

/**
 * 清單匯出（客戶、會員、訂單的 CSV，子專案 6 Task 20）：下載後看回應標頭，
 * `X-Export-Truncated: 1` 時說明只匯出了前 N 筆（N 是 `X-Export-Rows`），檔案最後一列也有同樣的說明。
 * 匯出的內容由後端依目前的身分產生（業務、倉管看到遮罩值），每次下載都寫匯出稽核。
 */
const props = defineProps<{ url: string; filename: string; label?: string }>();

const busy = ref(false);
const error = ref("");
const notice = ref("");

async function run(): Promise<void> {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  notice.value = "";
  const seen: { truncated: boolean; rows: string | null } = { truncated: false, rows: null };
  try {
    const failed = await downloadFile(props.url, props.filename, (headers) => {
      seen.truncated = headers.get("X-Export-Truncated") === "1";
      seen.rows = headers.get("X-Export-Rows");
    });
    if (failed) error.value = failed;
    else if (seen.truncated) notice.value = seen.rows ? `只匯出前 ${seen.rows} 筆，還有資料沒有匯出。` : "只匯出了一部分，還有資料沒有匯出。";
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <span class="lexp">
    <button type="button" class="btn btn--sm" :disabled="busy" data-testid="list-export" @click="run">{{ busy ? "匯出中…" : (label ?? "匯出 CSV") }}</button>
    <span v-if="notice" class="lexp__notice" role="status" data-testid="list-export-truncated">{{ notice }}</span>
    <span v-if="error" class="lexp__error" role="alert" data-testid="list-export-error">{{ error }}</span>
  </span>
</template>

<style scoped>
.lexp {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
  max-width: 100%;
}
.lexp__notice {
  color: var(--warn);
  font-size: 0.85rem;
}
.lexp__error {
  color: var(--danger);
  font-size: 0.85rem;
}
</style>
