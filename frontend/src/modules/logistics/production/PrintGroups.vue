<script setup lang="ts">
import { computed, ref } from "vue";
import type { LogConsignment } from "../../../api/types";
import { printGroups, printLabels } from "./logisticsApi";

/**
 * 列印標籤的按鈕：依後端的物流業者與寄送方式分組（不同超商或寄送方式要分開印，Task 15 `label_mixed`），
 * 每組一個按鈕、各自在按下時開一個新分頁。`testid` 區分畫面上的不同位置。
 */
const props = defineProps<{ items: LogConsignment[]; testid: string }>();
const groups = computed(() => printGroups(props.items));
const printing = ref("");
const error = ref("");

async function print(key: string, ids: string[]): Promise<void> {
  if (printing.value) return;
  printing.value = key;
  error.value = "";
  try {
    error.value = (await printLabels(ids)) ?? "";
  } finally {
    printing.value = "";
  }
}
</script>

<template>
  <div v-if="groups.length" class="ppage__actions logpr" :data-testid="testid">
    <button
      v-for="g in groups"
      :key="g.key"
      type="button"
      class="btn btn--primary"
      :disabled="Boolean(printing)"
      :data-testid="`${testid}-${g.key}`"
      @click="print(g.key, g.ids)"
    >
      列印標籤：{{ g.title }}（{{ g.ids.length }} 張）
    </button>
    <p v-if="groups.length > 1" class="ppage__meta logpr__note">不同超商或寄送方式的標籤要分開列印、一次最多 100 張，每個按鈕各開一個分頁。</p>
    <p v-if="error" class="ppage__error" role="alert" :data-testid="`${testid}-error`">{{ error }}</p>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.logpr {
  flex-wrap: wrap;
}
.logpr__note {
  flex-basis: 100%;
}
</style>
