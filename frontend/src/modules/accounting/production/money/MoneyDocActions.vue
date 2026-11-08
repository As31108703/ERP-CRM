<script setup lang="ts">
import { ref } from "vue";
import type { DocOut } from "../../../../api/types";
import VoidPanel from "../../../shared/production/VoidPanel.vue";
import "./money.css";

/**
 * 單據頁的次要按鈕與作廢：按鈕只照後端給的動作（`secondary`）與 `void.allowed`；
 * 不能作廢時顯示後端的原因與替代做法。作廢要填原因；後端拒絕時保留表單與原因，方便修正後再送。
 */
const props = defineProps<{
  doc: DocOut;
  secondary: { verb: string; label: string }[];
  busy?: boolean;
  run: (verb: string, label: string, body: Record<string, unknown>) => Promise<boolean>;
}>();

const voiding = ref(false);
const reason = ref("");
const reasonMissing = ref(false);

async function confirmVoid(): Promise<void> {
  const text = reason.value.trim();
  reasonMissing.value = !text;
  if (!text) return;
  if (await props.run("void", "作廢", { reason: text })) {
    voiding.value = false;
    reason.value = "";
  }
}

function onAlternative(): void {
  const alt = props.doc.void.alternative;
  if (alt?.verb) void props.run(alt.verb, alt.label, {});
}
</script>

<template>
  <div class="ppage__actions" data-testid="money-actions">
    <button v-for="a in secondary" :key="a.verb" type="button" class="btn" :disabled="busy" :data-testid="`verb-${a.verb}`" @click="run(a.verb, a.label, {})">{{ a.label }}</button>
    <button v-if="doc.void.allowed && !voiding" type="button" class="btn btn--ghost" :disabled="busy" data-testid="doc-void" @click="voiding = true">作廢</button>
  </div>
  <div v-if="voiding" class="erp-void" data-testid="void-form">
    <label class="field">
      <span class="field__label">作廢原因 *</span>
      <input v-model="reason" type="text" maxlength="200" data-testid="void-reason" />
    </label>
    <p v-if="reasonMissing" class="ppage__error" role="alert">請填寫作廢原因。</p>
    <div class="ppage__actions">
      <button type="button" class="btn btn--primary" :disabled="busy" data-testid="void-confirm" @click="confirmVoid">確定作廢</button>
      <button type="button" class="btn btn--ghost" @click="voiding = false">取消</button>
    </div>
  </div>
  <VoidPanel :void="doc.void" :busy="busy" @alternative="onAlternative" />
</template>
