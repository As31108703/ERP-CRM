<script setup lang="ts">
import PageHead from "../../shared/PageHead.vue";
import ExportPanel from "./ExportPanel.vue";

/**
 * 完整資料匯出包（`/company/export`，`company:export`）：自架版沒有「方案與帳單」，從這一頁申請與下載；
 * 雲端版同一個區塊也在「方案與帳單」裡。唯讀期間仍可使用（preflight R-30）。
 */
</script>

<template>
  <div class="ppage" data-testid="page-export">
    <PageHead code="COMPANY · EXPORT" title="完整資料匯出包" lead="把公司所有資料打包下載，自行保存或搬到別的系統。" />
    <section class="ppage__section">
      <ExportPanel compact />
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
