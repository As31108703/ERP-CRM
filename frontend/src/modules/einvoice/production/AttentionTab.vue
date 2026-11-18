<script setup lang="ts">
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import type { EinvAttentionItem } from "../../../api/types";
import { erpErrorMessage } from "../../shared/production/errors";
import { fetchAttention, invoicePath } from "./api";
import { countdownText } from "./countdown";
import "./einvoice.css";

/**
 * 需要處理：每筆一句原因（後端的 `title`）、下一步（`next_step`），有期限的加上倒數。
 * 原因與下一步都是後端的白話，照登；點號碼到發票明細處理。
 */
const emit = defineEmits<{ loaded: [count: number] }>();

const items = ref<EinvAttentionItem[]>([]);
const loading = ref(true);
const error = ref("");
const now = ref(new Date());

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const res = await fetchAttention();
    items.value = res.items;
    now.value = new Date();
    emit("loaded", res.count);
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loading.value = false;
  }
}

function key(item: EinvAttentionItem, i: number): string {
  return `${item.code}:${item.invoice_id ?? ""}:${item.allowance_id ?? ""}:${i}`;
}

onMounted(() => void load());
defineExpose({ reload: load });
</script>

<template>
  <div data-testid="einv-attention">
    <p v-if="error" class="ppage__error" role="alert" data-testid="einv-attention-error">{{ error }}</p>
    <p v-else-if="loading && !items.length" class="ppage__meta" role="status">讀取中…</p>
    <p v-else-if="!items.length" class="ppage__empty" data-testid="einv-attention-empty">目前沒有需要處理的發票。</p>
    <ul class="ppage__list">
      <li v-for="(item, i) in items" :key="key(item, i)" class="ppage__row" :data-testid="`einv-attention-${item.code}`">
        <div class="ppage__main einv-attention">
          <span class="ppage__name">
            <RouterLink v-if="item.invoice_id" :to="invoicePath(item.invoice_id)" data-testid="einv-attention-link">{{ item.number ?? item.source_doc_no ?? "這張發票" }}</RouterLink>
            <template v-else>{{ item.number ?? item.source_doc_no ?? "" }}</template>
            <span v-if="item.source_doc_no && item.number" class="ppage__meta">（{{ item.source_doc_no }}）</span>
          </span>
          <p class="einv-attention__reason" data-testid="einv-attention-title">{{ item.title }}</p>
          <p v-if="item.next_step" class="einv-attention__next" data-testid="einv-attention-next">{{ item.next_step }}</p>
          <p v-if="item.deadline_at" class="einv-attention__due" data-testid="einv-attention-countdown">{{ countdownText(item.deadline_at, now) }}</p>
        </div>
      </li>
    </ul>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
