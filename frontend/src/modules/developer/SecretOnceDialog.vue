<script setup lang="ts">
import { ref, watch } from "vue";
import Dialog from "../../ui/Dialog.vue";

/**
 * 只顯示一次的金鑰或密鑰（R-11 的 `reveal`）。原文只由父元件以 prop 傳入、存在父元件的區域狀態，
 * 父元件在 `close` 時清掉；這裡不寫入任何儲存。沒勾「我已妥善保存」前，關閉鈕停用，
 * Esc、點背景與右上角的關閉也都不會關。
 */
const props = defineProps<{ secret: string; title: string; lead: string }>();
const emit = defineEmits<{ close: [] }>();

const saved = ref(false);
const copyNote = ref("");

watch(
  () => props.secret,
  () => {
    saved.value = false;
    copyNote.value = "";
  },
);

async function copy(): Promise<void> {
  try {
    await navigator.clipboard.writeText(props.secret);
    copyNote.value = "已複製。";
  } catch {
    copyNote.value = "無法自動複製，請手動選取上面的文字複製。";
  }
}

function close(): void {
  if (!saved.value) return;
  emit("close");
}
</script>

<template>
  <Dialog :open="Boolean(secret)" :title="title" code="KEY" @close="close">
    <div class="dev-secret" data-testid="secret-dialog">
      <p class="dev-secret__lead">{{ lead }}</p>
      <code class="dev-secret__value" data-testid="secret-value">{{ secret }}</code>
      <div class="dev-secret__row">
        <button type="button" class="btn" data-testid="secret-copy" @click="copy">複製</button>
        <span class="dev-secret__note" role="status">{{ copyNote }}</span>
      </div>
      <label class="dev-secret__check">
        <input v-model="saved" type="checkbox" data-testid="secret-saved" />
        我已妥善保存
      </label>
      <p v-if="!saved" class="dev-secret__note">勾選「我已妥善保存」才能關閉；關閉後就不會再顯示。</p>
      <div class="dev-secret__row">
        <button type="button" class="btn btn--primary" :disabled="!saved" data-testid="secret-close" @click="close">關閉</button>
      </div>
    </div>
  </Dialog>
</template>

<style scoped>
.dev-secret {
  display: grid;
  gap: 12px;
}
.dev-secret__lead {
  margin: 0;
}
.dev-secret__value {
  display: block;
  padding: 10px 12px;
  border: 1px solid var(--line);
  font-family: var(--font-mono);
  word-break: break-all;
  user-select: all;
}
.dev-secret__row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}
.dev-secret__check {
  display: flex;
  gap: 8px;
  align-items: center;
  font-weight: 600;
}
.dev-secret__note {
  margin: 0;
  color: var(--ink-dim);
  font-size: 0.92em;
}
</style>
