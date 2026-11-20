<script setup lang="ts">
import { nextTick, ref } from "vue";
import type { PrivacyLookup } from "../../../api/types";

/**
 * 第 3 步「系統告訴你哪些會刪、哪些依法保留到哪一天」：照登後端的確認句（`plan.summary`）、
 * 立即遮蔽的客戶關係資料、每張依法保留的帳務單據與保留期限（`retained_label`，「依法保留至 2036/12/31」），
 * 以及停止利用的說明（`stop_use_explain`，含「稽核紀錄中舊的客戶名稱不會改寫」）。
 * 二次確認：先按「停止利用並遮蔽」，再按「確定停止利用」才送出；換按鈕時焦點跟著移動。
 */
const props = defineProps<{ plan: PrivacyLookup["plan"]; explain: string; busy?: boolean; disabled?: boolean; reason?: string | null }>();
const emit = defineEmits<{ confirm: []; cancel: [] }>();

const confirming = ref(false);
const confirmBtn = ref<HTMLButtonElement | null>(null);
const startBtn = ref<HTMLButtonElement | null>(null);

async function ask(): Promise<void> {
  confirming.value = true;
  await nextTick();
  confirmBtn.value?.focus();
}

async function back(): Promise<void> {
  confirming.value = false;
  await nextTick();
  startBtn.value?.focus();
}

function confirm(): void {
  if (props.busy || props.disabled) return;
  emit("confirm");
}
</script>

<template>
  <div class="eplan" data-testid="erase-plan">
    <p class="eplan__summary" data-testid="erase-summary">{{ plan.summary }}</p>
    <div v-if="plan.erase.length" class="eplan__block">
      <h4 class="eplan__title">立即遮蔽（<span class="num">{{ plan.erase.length }}</span> 筆）</h4>
      <ul class="ppage__list">
        <li v-for="h in plan.erase" :key="`${h.target_table}:${h.target_id}`" class="ppage__row" data-testid="erase-item">
          <span class="ppage__name">{{ h.display }}</span>
          <span class="ppage__meta">{{ h.label }}</span>
        </li>
      </ul>
    </div>
    <div v-if="plan.restrict.length" class="eplan__block">
      <h4 class="eplan__title">依法保留的帳務單據（<span class="num">{{ plan.restrict.length }}</span> 張）</h4>
      <ul class="ppage__list">
        <li v-for="r in plan.restrict" :key="`${r.hit.target_table}:${r.hit.target_id}`" class="ppage__row" data-testid="retain-item">
          <span class="ppage__name">{{ r.hit.label }} {{ r.hit.display }}</span>
          <span class="ppage__meta" data-testid="retain-until">{{ r.retained_label }}</span>
        </li>
      </ul>
    </div>
    <p class="ppage__meta" data-testid="stop-use-explain">{{ explain }}</p>
    <div class="ppage__actions">
      <template v-if="!confirming">
        <button ref="startBtn" type="button" class="btn btn--primary" :disabled="busy || disabled" :title="reason ?? undefined" data-testid="erase-start" @click="ask">停止利用並遮蔽</button>
        <button type="button" class="btn btn--ghost" :disabled="busy" @click="emit('cancel')">回上一步</button>
      </template>
      <template v-else>
        <p class="eplan__warn" role="alert">確定要停止利用嗎？客戶關係資料會立即遮蔽，無法復原。</p>
        <button ref="confirmBtn" type="button" class="btn btn--primary" :disabled="busy || disabled" data-testid="erase-confirm" @click="confirm">{{ busy ? "處理中…" : "確定停止利用" }}</button>
        <button type="button" class="btn btn--ghost" :disabled="busy" data-testid="erase-back" @click="back">先不要</button>
      </template>
    </div>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.eplan__summary {
  margin: 0 0 8px;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.eplan__block {
  margin: 8px 0;
}
.eplan__title {
  margin: 0 0 4px;
  font-size: 0.95rem;
}
.eplan__warn {
  flex-basis: 100%;
  margin: 0;
  color: var(--danger);
}
</style>
