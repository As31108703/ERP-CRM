<script setup lang="ts">
import type { EinvReminder } from "../../../api/types";
import { yuan } from "./api";

/**
 * 平台開立提醒（§5.8）：規定要在平台加值中心開的發票（例如 momo 點數折抵的部分），開完後回來登錄號碼。
 * 每筆的說明照登後端的 `text`；按「登錄號碼」打開預填金額的登錄表單。還沒讀到（`loaded` 為 false）時顯示「讀取中…」。
 */
withDefaults(defineProps<{ items: EinvReminder[]; error?: string; loaded?: boolean }>(), { error: "", loaded: true });
const emit = defineEmits<{ register: [reminder: EinvReminder] }>();
</script>

<template>
  <div data-testid="reminders">
    <p v-if="error" class="ppage__error" role="alert" data-testid="reminders-error">{{ error }}</p>
    <p v-else-if="!loaded" class="ppage__meta" role="status" data-testid="reminders-loading">讀取中…</p>
    <p v-else-if="!items.length" class="ppage__empty" data-testid="reminders-empty">目前沒有要到平台開立的發票。</p>
    <ul v-else class="ppage__list">
      <li v-for="r in items" :key="r.id" class="ppage__row" :data-testid="`reminder-${r.id}`">
        <div class="ppage__main">
          <span class="ppage__name">{{ r.text }}</span>
          <span class="ppage__meta"><span class="num">{{ yuan(r.amount) }}</span> 元<template v-if="r.source_doc_no">・{{ r.source_doc_no }}</template></span>
        </div>
        <button type="button" class="btn btn--sm btn--primary" :data-testid="`reminder-register-${r.id}`" @click="emit('register', r)">登錄號碼</button>
      </li>
    </ul>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
