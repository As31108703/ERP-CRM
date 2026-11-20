<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { LabelOption, PrivacyHit, PrivacyLookup } from "../../../api/types";
import { erpErrorMessage } from "../../shared/production/errors";
import { lookupSubject, type SubjectKey } from "./privacyApi";

/**
 * 第 1 步「找到這個人」：查找方式只有後端給的幾種（`/privacy/options` 的 `key_kinds`：email、手機、
 * 統一編號、會員編號、紀錄編號，沒有姓名；R-29），查找鍵以 POST body 送出（不進網址）。
 * 結果依來源分組顯示。查找鍵與結果只放在元件的區域狀態，換頁就清掉。
 */
const props = defineProps<{ keyKinds: LabelOption[]; disabled?: boolean }>();
/** `searching`：開始新的查找（頁面先作廢上一次的結果與停止利用的計畫）；`cleared`：查找失敗。 */
const emit = defineEmits<{ found: [key: SubjectKey, result: PrivacyLookup]; searching: []; cleared: [] }>();

const kind = ref(props.keyKinds[0]?.value ?? "");
const value = ref("");
const busy = ref(false);
const error = ref("");
const result = ref<PrivacyLookup | null>(null);

watch(
  () => props.keyKinds,
  (kinds) => {
    if (!kinds.some((k) => k.value === kind.value)) kind.value = kinds[0]?.value ?? "";
  },
);

/** 依來源（後端的 `label`）分組，保持後端的順序。 */
const groups = computed(() => {
  const out: { label: string; hits: PrivacyHit[] }[] = [];
  for (const hit of result.value?.hits ?? []) {
    const group = out.find((g) => g.label === hit.label);
    if (group) group.hits.push(hit);
    else out.push({ label: hit.label, hits: [hit] });
  }
  return out;
});

async function submit(): Promise<void> {
  if (busy.value || props.disabled) return;
  error.value = "";
  const key = { key_kind: kind.value, key_value: value.value.trim() };
  if (!key.key_value) {
    error.value = "請輸入要查找的內容。";
    return;
  }
  busy.value = true;
  result.value = null;
  emit("searching");
  try {
    result.value = await lookupSubject(key);
    emit("found", key, result.value);
  } catch (err) {
    result.value = null;
    error.value = erpErrorMessage(err);
    emit("cleared");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="slook" data-testid="subject-lookup">
    <form class="slook__form" novalidate @submit.prevent="submit">
      <label class="field">
        <span class="field__label">用什麼找</span>
        <select v-model="kind" data-testid="lookup-kind">
          <option v-for="k in keyKinds" :key="k.value" :value="k.value">{{ k.label }}</option>
        </select>
      </label>
      <label class="field slook__value">
        <span class="field__label">內容</span>
        <input v-model="value" type="text" maxlength="200" autocomplete="off" spellcheck="false" data-testid="lookup-value" />
      </label>
      <button type="submit" class="btn btn--primary" :disabled="busy || disabled" data-testid="lookup-submit">{{ busy ? "查找中…" : "查找" }}</button>
    </form>
    <p class="ppage__meta">不能用姓名查找：同名同姓的人很多，請用當事人提供的 email、手機或編號。</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="lookup-error">{{ error }}</p>
    <template v-if="result">
      <p v-if="groups.length === 0" class="ppage__empty" data-testid="lookup-empty">沒有找到這個人的資料。</p>
      <div v-for="g in groups" :key="g.label" class="slook__group" data-testid="lookup-group">
        <h4 class="slook__label">{{ g.label }}（<span class="num">{{ g.hits.length }}</span> 筆）</h4>
        <ul class="ppage__list">
          <li v-for="h in g.hits" :key="`${h.target_table}:${h.target_id}`" class="ppage__row">
            <span class="ppage__name">{{ h.display }}</span>
            <span v-if="h.doc_date" class="ppage__meta">{{ h.doc_date }}</span>
          </li>
        </ul>
      </div>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.slook__form {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 8px 12px;
}
.slook__value {
  flex: 1 1 220px;
  min-width: 0;
}
.slook__value input {
  width: 100%;
}
.slook__group {
  margin-top: 10px;
}
.slook__label {
  margin: 0 0 4px;
  font-size: 0.95rem;
}
</style>
