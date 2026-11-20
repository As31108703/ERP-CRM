<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import type { CompanyExport } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { formatDateTime } from "../../../lib/format";
import { useWriteGuard } from "../../../lib/writeGuard";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { BILLING_API, EXPORT_FILENAME, fetchExports, sizeText } from "./billingApi";

/**
 * 完整資料匯出包（`company:export`，只有老闆）：申請（同一天重複申請回同一個）、清單與下載。
 * 唯讀期間仍可申請與下載（preflight R-30 的允許清單）。說明（內容與下載期限）與狀態名稱照登後端。
 * 開始下載（請求成功、檔案交給瀏覽器）時 emit `downloaded`。
 * `compact`：停止訂閱對話框裡的精簡版（不顯示標題）。
 */
const props = withDefaults(defineProps<{ compact?: boolean }>(), { compact: false });
const emit = defineEmits<{ downloaded: [] }>();

const store = useWorkspaceStore();
const guard = useWriteGuard({ allowedWhenReadOnly: true });

const items = ref<CompanyExport[]>([]);
/** 後端的說明（內容與下載期限）；讀到之前不顯示。 */
const explain = ref("");
const loadError = ref("");
const error = ref("");
const notice = ref("");
const loading = ref(false);
const downloading = ref<string | null>(null);

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = "";
  try {
    const view = await fetchExports();
    items.value = Array.isArray(view?.items) ? view.items : [];
    explain.value = typeof view?.explain === "string" ? view.explain : "";
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  } finally {
    loading.value = false;
  }
}
onMounted(load);

const queued = computed(() => items.value.some((x) => x.status === "queued"));

async function request(): Promise<void> {
  if (store.busy || guard.disabled.value) return;
  error.value = "";
  notice.value = "";
  const res = await store.run("POST", BILLING_API.exportRequest, {}, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
  } else {
    notice.value = "已申請。匯出包產生後會寄信通知老闆，也可以按「重新整理」查看。";
  }
  await load();
}

async function download(item: CompanyExport): Promise<void> {
  if (downloading.value) return;
  downloading.value = item.id;
  error.value = "";
  try {
    const failed = await downloadFile(BILLING_API.exportDownload(item.id), EXPORT_FILENAME);
    if (failed) {
      error.value = failed;
      await load();
    } else {
      emit("downloaded");
    }
  } finally {
    downloading.value = null;
  }
}

defineExpose({ load });
</script>

<template>
  <div class="xpanel" data-testid="export-panel">
    <div v-if="!props.compact" class="ppage__section-head">
      <h2 class="ppage__section-title">完整資料匯出包</h2>
    </div>
    <p v-if="explain" class="ppage__lead" data-testid="export-explain">{{ explain }}</p>
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="export-error">{{ error }}</p>
    <p v-if="notice" class="ppage__ok" role="status" data-testid="export-notice">{{ notice }}</p>
    <div class="ppage__actions">
      <button
        type="button"
        class="btn btn--primary btn--sm"
        :disabled="store.busy || guard.disabled.value"
        :title="guard.reason.value ?? undefined"
        data-testid="export-request"
        @click="request"
      >
        申請完整資料匯出包
      </button>
      <button type="button" class="btn btn--ghost btn--sm" :disabled="loading" data-testid="export-refresh" @click="load">
        {{ queued ? "重新整理（產生中）" : "重新整理" }}
      </button>
    </div>
    <p v-if="items.length === 0 && !loadError" class="ppage__empty">還沒有申請過匯出包。</p>
    <ul v-else class="ppage__list">
      <li v-for="x in items" :key="x.id" class="ppage__row" :data-testid="`export-${x.id}`">
        <div class="ppage__main">
          <span class="ppage__name">{{ formatDateTime(x.created_at) }} 申請</span>
          <span class="ppage__meta">
            <template v-if="x.expires_at && x.status === 'ready'">{{ formatDateTime(x.expires_at) }} 前可以下載</template>
            <template v-if="sizeText(x.size_bytes)"> · {{ sizeText(x.size_bytes) }}</template>
          </span>
        </div>
        <span class="badge" :class="{ 'badge--ok': x.status === 'ready', 'badge--warn': x.status === 'queued' || x.status === 'failed', 'badge--muted': x.status === 'expired' }">
          {{ x.status_label ?? x.status }}
        </span>
        <div class="ppage__actions">
          <button
            v-if="x.status === 'ready'"
            type="button"
            class="btn btn--sm"
            :disabled="downloading !== null"
            :data-testid="`export-download-${x.id}`"
            @click="download(x)"
          >
            {{ downloading === x.id ? "下載中…" : "下載" }}
          </button>
        </div>
      </li>
    </ul>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.xpanel {
  display: grid;
  gap: 12px;
}
</style>
