<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { useWriteGuard } from "../../../lib/writeGuard";
import { useWorkspaceStore } from "../../../stores/workspace";
import Dialog from "../../../ui/Dialog.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { BILLING_API } from "./billingApi";
import ExportPanel from "./ExportPanel.vue";

/**
 * 停止訂閱（兩段確認）：
 * 1. 說明（後端的 `cancel_explain`：唯讀 90 天後刪除、資料怎麼處理）；
 * 2. 申請並下載完整資料匯出包，勾選「我已下載並保存完整資料」才能送出
 *    （後端沒有勾選時回 422 `download_confirm_required`，訊息照登）。
 * 唯讀期間也可以停止訂閱（R-30 允許清單）。
 */
const props = defineProps<{ open: boolean; explain: string }>();
const emit = defineEmits<{ close: []; done: [] }>();

const store = useWorkspaceStore();
const guard = useWriteGuard({ allowedWhenReadOnly: true });

const step = ref<1 | 2>(1);
const confirmed = ref(false);
const error = ref("");

watch(
  () => props.open,
  (open) => {
    if (!open) return;
    step.value = 1;
    confirmed.value = false;
    error.value = "";
  },
);

const canSubmit = computed(() => confirmed.value && !store.busy && !guard.disabled.value);

async function submit(): Promise<void> {
  if (!canSubmit.value) return;
  error.value = "";
  const res = await store.run("POST", BILLING_API.cancel, { confirm_downloaded: true }, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  emit("done");
}
</script>

<template>
  <Dialog :open="open" title="停止訂閱" code="BILLING · CANCEL" wide @close="emit('close')">
    <div class="cdlg" data-testid="cancel-dialog">
      <ol class="cdlg__steps" aria-label="停止訂閱的步驟">
        <li :class="{ 'is-current': step === 1 }" :aria-current="step === 1 ? 'step' : undefined">1. 了解停止訂閱後的資料處理</li>
        <li :class="{ 'is-current': step === 2 }" :aria-current="step === 2 ? 'step' : undefined">2. 下載完整資料並確認</li>
      </ol>
      <template v-if="step === 1">
        <p class="cdlg__explain" data-testid="cancel-explain">{{ explain }}</p>
      </template>
      <template v-else>
        <ExportPanel compact />
        <label class="cdlg__check">
          <input v-model="confirmed" type="checkbox" data-testid="cancel-confirm" />
          <span>我已下載並保存完整資料</span>
        </label>
        <p v-if="guard.reason.value" class="cdlg__blocked" role="alert">{{ guard.reason.value }}</p>
      </template>
      <p v-if="error" class="cdlg__error" role="alert" data-testid="cancel-error">{{ error }}</p>
    </div>
    <template #footer>
      <button type="button" class="btn btn--ghost" @click="emit('close')">先不要</button>
      <button v-if="step === 1" type="button" class="btn btn--primary" data-testid="cancel-next" @click="step = 2">下一步</button>
      <template v-else>
        <button type="button" class="btn btn--ghost" @click="step = 1">上一步</button>
        <button
          type="button"
          class="btn btn--danger"
          :disabled="!canSubmit"
          :title="guard.reason.value ?? (confirmed ? undefined : '請先勾選「我已下載並保存完整資料」')"
          data-testid="cancel-submit"
          @click="submit"
        >
          {{ store.busy ? "處理中…" : "停止訂閱" }}
        </button>
      </template>
    </template>
  </Dialog>
</template>

<style scoped>
.cdlg {
  display: grid;
  gap: 12px;
}
.cdlg__steps {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: 0.85rem;
  color: var(--ink-dim);
}
.cdlg__steps .is-current {
  color: var(--ink);
  font-weight: 600;
}
.cdlg__explain {
  margin: 0;
  white-space: pre-line;
  line-height: 1.7;
}
.cdlg__check {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-height: 40px;
  font-weight: 600;
}
.cdlg__check input {
  width: 18px;
  height: 18px;
  min-height: auto;
}
.cdlg__blocked,
.cdlg__error {
  margin: 0;
  padding: 8px 10px;
  border-left: 3px solid var(--danger);
  background: color-mix(in srgb, var(--danger) 10%, transparent);
}
</style>
