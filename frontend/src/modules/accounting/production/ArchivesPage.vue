<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccYearItem, ArchivesOut } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { asApiError } from "./components/accountingApi";
import { actionOf, BK_API, fetchArchives, retentionText } from "./components/bookkeeperApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";

/**
 * 年度封存（`/erp/accounting/archives`）：每個年度的狀態、保存年限（「憑證保存至…、帳簿保存至…」）與封存包下載。
 * 「匯出全部年度封存包」「會計作業說明」兩個按鈕只照後端的 `actions`，下載檔名用動作的 `file_name`
 * （帶公司統一編號，記帳士下載好幾家不會同名）。下載一律以 fetch 帶公司標頭。
 */
const store = useWorkspaceStore();
const data = shallowRef<ArchivesOut | null>(null);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const downloadError = ref("");

const exportAction = computed(() => actionOf(data.value?.actions, "export_all"));
const manualAction = computed(() => actionOf(data.value?.actions, "manual"));

async function load(): Promise<void> {
  loadError.value = null;
  try {
    data.value = await fetchArchives();
  } catch (err) {
    loadError.value = asApiError(err, "讀不到年度封存，請稍後再試。");
  }
}

async function download(url: string, name: string): Promise<void> {
  downloadError.value = (await downloadFile(url, name)) ?? "";
}

const downloadYear = (y: AccYearItem) => download(BK_API.yearArchive(y.fiscal_year), y.archive_file_name);

async function exportAll(): Promise<void> {
  if (!exportAction.value || store.busy) return;
  error.value = null;
  downloadError.value = "";
  const res = await store.run<{ result: string | null }>("POST", BK_API.exportAll, {}, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有匯出成功，請再試一次。");
    return;
  }
  if (!res.result) {
    error.value = asApiError(null, "已送出，但沒有收到下載檔；請稍後再試。");
    return;
  }
  await download(BK_API.exportDownload(res.result), exportAction.value.file_name || exportAction.value.label);
}

onMounted(load);
</script>

<template>
  <div class="ppage" data-testid="page-archives">
    <PageHead code="ARCH" title="年度封存" lead="年結時會產生年度封存包（帳簿與報表 PDF、傳票 CSV、原始憑證與檔案雜湊清單），可以隨時重新下載。">
      <RouterLink to="/erp/accounting/year-close" class="btn btn--ghost">年結</RouterLink>
    </PageHead>
    <PlainError :error="loadError" testid="archives-load-error" />
    <LoadingNote v-if="!data && !loadError" testid="archives-loading" />
    <PlainError :error="error" testid="archives-error" />
    <p v-if="downloadError" class="ppage__error" role="alert" data-testid="archives-download-error">{{ downloadError }}</p>
    <template v-if="data">
      <div class="ppage__actions">
        <button v-if="exportAction" type="button" class="btn" :disabled="store.busy" data-testid="archives-export-all" @click="exportAll">{{ exportAction.label }}</button>
        <button v-if="manualAction" type="button" class="btn btn--ghost" data-testid="archives-manual" @click="download(BK_API.manual, manualAction.file_name || manualAction.label)">{{ manualAction.label }}</button>
      </div>
      <section class="ppage__section">
        <p v-if="!data.items.length" class="ppage__empty">還沒有年度。</p>
        <ul class="ppage__list" data-testid="archives">
          <li v-for="y in data.items" :key="y.fiscal_year" class="ppage__row" :data-testid="`archive-${y.fiscal_year}`">
            <div class="ppage__main">
              <span class="ppage__name">{{ y.fiscal_year_label }}</span>
              <span class="ppage__meta">{{ y.status_label }}</span>
              <span class="ppage__meta" :data-testid="`archive-retention-${y.fiscal_year}`">{{ retentionText(y.retention) }}</span>
            </div>
            <button v-if="y.archive_ready" type="button" class="btn btn--sm" :data-testid="`archive-download-${y.fiscal_year}`" @click="downloadYear(y)">下載封存包</button>
          </li>
        </ul>
      </section>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
