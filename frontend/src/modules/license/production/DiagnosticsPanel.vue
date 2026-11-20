<script setup lang="ts">
import { onMounted, ref, shallowRef } from "vue";
import type { DiagnosticsPreview, MutationResult } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { useWriteGuard } from "../../../lib/writeGuard";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { DIAGNOSTICS_FILENAME, fetchDiagnosticsPreview, LICENSE_PATHS } from "./licenseApi";

/**
 * 診斷包（自架版、只有老闆）：先列出診斷包裡每個檔案與內容摘要（`GET …/diagnostics/preview`），
 * 勾選「我已看過內容」後才能產生與下載。說明（內容、下載期限、「系統不會自動把診斷包傳給我們」）照登後端。
 * 下載代碼（`reveal.token`）只放在這個函式的區域變數，下載完就丟掉。唯讀期間仍可產生（R-30）。
 */
const store = useWorkspaceStore();
const guard = useWriteGuard({ allowedWhenReadOnly: true });

const preview = shallowRef<DiagnosticsPreview | null>(null);
const loadError = ref("");
const error = ref("");
const done = ref("");
const acknowledged = ref(false);
const working = ref(false);

const loading = ref(false);

/** 讀取（或重新讀取）預覽；換了一份預覽就要重新勾選「我已看過內容」。 */
async function load(): Promise<void> {
  if (loading.value) return;
  loading.value = true;
  loadError.value = "";
  acknowledged.value = false;
  try {
    preview.value = await fetchDiagnosticsPreview();
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  } finally {
    loading.value = false;
  }
}
onMounted(load);

async function generate(): Promise<void> {
  if (!acknowledged.value || working.value || store.busy || guard.disabled.value) return;
  working.value = true;
  error.value = "";
  done.value = "";
  try {
    const res = await store.run<MutationResult>("POST", LICENSE_PATHS.diagnostics, {}, { localError: true });
    if (res === null) {
      error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
      return;
    }
    const token = res.reveal?.token;
    if (!token) {
      error.value = "這次沒有拿到下載代碼（可能是重送的結果），請再按一次「產生並下載」。";
      return;
    }
    const failed = await downloadFile(LICENSE_PATHS.diagnosticsDownload(token), DIAGNOSTICS_FILENAME);
    if (failed) error.value = failed;
    else done.value = "已開始下載診斷包。需要協助時，請自行把這個檔案寄給客服。";
  } finally {
    working.value = false;
  }
}
</script>

<template>
  <section class="ppage__section" data-testid="diagnostics-panel">
    <h2 class="ppage__section-title">診斷包</h2>
    <div v-if="loadError" class="ppage__actions">
      <p class="ppage__error" role="alert" data-testid="diagnostics-load-error">{{ loadError }}</p>
      <button type="button" class="btn btn--sm" :disabled="loading" data-testid="diagnostics-reload" @click="load">{{ loading ? "讀取中…" : "重新讀取" }}</button>
    </div>
    <template v-if="preview">
      <p class="ppage__lead" data-testid="diagnostics-explain">{{ preview.explain }}</p>
      <div class="diag__head">
        <h3 class="diag__title">診斷包裡有這些檔案</h3>
        <!-- 讀取失敗時錯誤列已有「重新讀取」，這裡不重複 -->
        <button v-if="!loadError" type="button" class="btn btn--sm btn--ghost" :disabled="loading" data-testid="diagnostics-reload" @click="load">{{ loading ? "讀取中…" : "重新讀取" }}</button>
      </div>
      <ul class="ppage__list" data-testid="diagnostics-files">
        <li v-for="f in preview.files" :key="f.name" class="ppage__row">
          <div class="ppage__main">
            <span class="ppage__name num">{{ f.name }}</span>
            <span class="ppage__meta">{{ f.summary }}</span>
          </div>
        </li>
      </ul>
      <label class="ppage__check">
        <input v-model="acknowledged" type="checkbox" data-testid="diagnostics-ack" />
        我已看過內容
      </label>
      <div class="ppage__actions">
        <button
          type="button"
          class="btn btn--primary"
          :disabled="!acknowledged || working || store.busy || guard.disabled.value"
          :title="guard.reason.value ?? undefined"
          aria-describedby="diagnostics-hint"
          data-testid="diagnostics-generate"
          @click="generate"
        >
          {{ working ? "產生中…" : "產生並下載" }}
        </button>
      </div>
      <p id="diagnostics-hint" class="ppage__meta">{{ acknowledged ? "產生後會直接下載到這台電腦。" : "請先看過上面的檔案清單，勾選「我已看過內容」後才能產生。" }}</p>
    </template>
    <p v-if="error" class="ppage__error" role="alert" data-testid="diagnostics-error">{{ error }}</p>
    <p v-if="done" class="ppage__ok" role="status" data-testid="diagnostics-done">{{ done }}</p>
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.diag__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 12px;
  margin: 12px 0 4px;
}
.diag__title {
  margin: 0;
  font-size: 0.95rem;
}
</style>
