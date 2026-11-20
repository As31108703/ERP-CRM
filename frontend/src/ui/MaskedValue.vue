<script setup lang="ts">
import { ref, watch } from "vue";
import { mutateTransient } from "../api/client";
import type { MutationResult } from "../api/types";
import { useWriteGuard } from "../lib/writeGuard";
import { erpErrorMessage } from "../modules/shared/production/errors";

/**
 * 遮罩的個資（例如業務看到的 `0912***678`）：旁邊的「顯示」按鈕呼叫 `POST /api/v1/privacy/reveal`
 * （命令 `pii.reveal`，後端每次寫稽核），成功後在這裡顯示完整值。
 * 完整值只放在這個元件的區域狀態：不寫進 store、網址或瀏覽器儲存，換頁（元件卸載）或資料換了就清掉；
 * 「隱藏」也會清掉。`masked` 由頁面依後端輸出的 `pii_masked` 決定（看得到完整值的人沒有按鈕）。
 * 已依當事人請求限制顯示的資料，後端回 403 `pii_restricted`，訊息照登。
 */
const props = withDefaults(
  defineProps<{ value: string | null | undefined; targetKind: string; targetId: string; field: string; masked?: boolean; label?: string }>(),
  { masked: true, label: "個資" },
);

const guard = useWriteGuard({ allowedWhenReadOnly: true });
const revealed = ref<string | null>(null);
const error = ref("");
const loading = ref(false);

watch(
  () => [props.value, props.targetKind, props.targetId, props.field],
  () => {
    revealed.value = null;
    error.value = "";
  },
);

/**
 * 同一個按鈕切換「顯示／隱藏」（焦點留在按鈕上）。名稱本身就說出動作（「顯示完整電話」／「隱藏完整電話」），
 * 所以不另用 `aria-pressed`（名稱會變的按鈕不再標示按下狀態，避免「隱藏…，已按下」的矛盾報讀）。
 */
function toggle(): void {
  if (revealed.value !== null) revealed.value = null;
  else void reveal();
}

async function reveal(): Promise<void> {
  if (loading.value || revealed.value !== null || guard.disabled.value) return;
  loading.value = true;
  error.value = "";
  try {
    const res = await mutateTransient<MutationResult>("POST", "/api/v1/privacy/reveal", {
      target_kind: props.targetKind,
      target_id: props.targetId,
      field: props.field,
    });
    revealed.value = typeof res?.reveal?.value === "string" ? res.reveal.value : "";
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loading.value = false;
  }
}

</script>

<template>
  <span class="mval" data-testid="masked-value">
    <span class="mval__text" aria-live="polite" :data-testid="`masked-${field}`">{{ revealed ?? value ?? "" }}</span>
    <button
      v-if="masked && value"
      type="button"
      class="mval__btn"
      :disabled="loading || (revealed === null && guard.disabled.value)"
      :title="guard.reason.value ?? undefined"
      data-testid="masked-toggle"
      @click="toggle"
    >
      <!-- 無障礙名稱以看得到的「顯示／隱藏」開頭（語音操作說得出來），欄位名稱只給報讀器 -->
      <template v-if="loading">讀取中…</template>
      <template v-else>{{ revealed === null ? "顯示" : "隱藏" }}<span class="sr-only">完整{{ label }}</span></template>
    </button>
    <span v-if="error" class="mval__error" role="alert" data-testid="masked-error">{{ error }}</span>
  </span>
</template>

<style scoped>
.mval {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 6px;
  max-width: 100%;
  overflow-wrap: anywhere;
}
.mval__btn {
  padding: 0 6px;
  border: 1px solid var(--line-strong);
  background: transparent;
  color: var(--accent);
  font: inherit;
  font-size: 0.8rem;
  line-height: 1.6;
  cursor: pointer;
}
.mval__btn:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}
.mval__btn:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 1px;
}
.mval__error {
  flex-basis: 100%;
  color: var(--danger);
  font-size: 0.8rem;
}
</style>
