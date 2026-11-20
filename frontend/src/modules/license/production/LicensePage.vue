<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useWriteGuard } from "../../../lib/writeGuard";
import { useLicenseStore } from "../../../stores/license";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import PageHead from "../../shared/PageHead.vue";
import DiagnosticsPanel from "./DiagnosticsPanel.vue";
import { LICENSE_FILE_MAX, LICENSE_PATHS, readLicenseFile } from "./licenseApi";

/**
 * 系統授權（`/company/license`，自架版、`license:manage`，只有老闆）：
 * - 授權摘要（後端的 `footer` 句）、狀態（`state_label`）與剩餘天數、後端的說明（`message`）；
 *   伺服器時間異常（`clock_skew`）時說明以警示色顯示（句子由後端給）；
 * - 上傳授權檔：讀成文字送 `license.upload`（`{text}`），錯誤訊息照登後端；
 * - 診斷包（`DiagnosticsPanel`）。
 * 唯讀期間仍可上傳與產生診斷包（R-30）。
 */
const store = useWorkspaceStore();
const license = useLicenseStore();
const guard = useWriteGuard({ allowedWhenReadOnly: true });

const data = computed(() => license.data);
const fileInput = ref<HTMLInputElement | null>(null);
const fileName = ref("");
const fileText = ref("");
const error = ref("");
const done = ref("");

onMounted(() => void license.load());

async function pick(event: Event): Promise<void> {
  error.value = "";
  done.value = "";
  fileText.value = "";
  const file = (event.target as HTMLInputElement).files?.[0];
  fileName.value = file?.name ?? "";
  if (!file) return;
  if (file.size > LICENSE_FILE_MAX) {
    error.value = "這個檔案太大，不是授權檔。請選擇我們提供的授權檔。";
    return;
  }
  try {
    fileText.value = await readLicenseFile(file);
  } catch {
    error.value = "讀不到這個檔案，請再選一次。";
  }
}

async function upload(): Promise<void> {
  if (!fileText.value || store.busy || guard.disabled.value) return;
  error.value = "";
  done.value = "";
  const res = await store.run("POST", LICENSE_PATHS.upload, { text: fileText.value }, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  fileText.value = "";
  fileName.value = "";
  if (fileInput.value) fileInput.value.value = "";
  await license.load();
  done.value = "授權檔已上傳。";
}
</script>

<template>
  <div class="ppage" data-testid="page-license">
    <PageHead code="COMPANY · LICENSE" title="系統授權" lead="查看這套系統的授權狀態、上傳新的授權檔，需要客服協助時可以產生診斷包。" />

    <section class="ppage__section" data-testid="license-summary">
      <h2 class="ppage__section-title">授權狀態</h2>
      <template v-if="data">
        <p v-if="data.footer" class="ppage__lead" data-testid="license-footer-text">{{ data.footer }}</p>
        <p class="lic__state">
          <span class="badge" :class="{ 'badge--ok': data.state === 'valid', 'badge--warn': data.state !== 'valid' }" data-testid="license-state">{{ data.state_label }}</span>
          <span v-if="data.days_left !== null" class="ppage__meta" data-testid="license-days">剩餘 <span class="num">{{ data.days_left }}</span> 天</span>
        </p>
        <p v-if="data.clock_skew" class="lic__skew" role="alert" data-testid="license-clock-skew">{{ data.message }}</p>
        <p v-else-if="data.message" class="ppage__meta" data-testid="license-message">{{ data.message }}</p>
      </template>
      <p v-else class="ppage__empty">讀取中…</p>
    </section>

    <section class="ppage__section" data-testid="license-upload">
      <h2 class="ppage__section-title">上傳授權檔</h2>
      <form class="ppage__form" novalidate @submit.prevent="upload">
        <label class="field">
          <span class="field__label">授權檔</span>
          <input ref="fileInput" type="file" accept=".lic,.txt,text/plain" data-testid="license-file" @change="pick" />
        </label>
        <p v-if="fileName && fileText" class="ppage__meta">已選擇「{{ fileName }}」</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="!fileText || store.busy || guard.disabled.value" :title="guard.reason.value ?? undefined" data-testid="license-upload-submit">上傳</button>
        </div>
      </form>
      <p v-if="error" class="ppage__error" role="alert" data-testid="license-error">{{ error }}</p>
      <p v-if="done" class="ppage__ok" role="status" data-testid="license-done">{{ done }}</p>
    </section>

    <DiagnosticsPanel />
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.lic__state {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
  margin: 8px 0;
}
.lic__skew {
  margin: 8px 0;
  padding: 8px 12px;
  border-left: 3px solid var(--danger);
  background: color-mix(in srgb, var(--danger) 10%, var(--surface));
  color: var(--danger);
  overflow-wrap: anywhere;
}
</style>
