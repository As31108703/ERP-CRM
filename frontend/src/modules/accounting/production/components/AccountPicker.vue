<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import type { AccountOut } from "../../../../api/types";
import { accountText, matchesAccount } from "./accountingApi";
import { loadChart } from "./useChart";

/**
 * 科目選擇：只列可入帳、未封存的科目；每列是「代碼 名稱」加一句白話說明（後端的 `explanation`）。
 * 搜尋比對代碼或名稱。`filter` 可再縮小範圍（例如只列費用類）。
 */
const props = withDefaults(
  defineProps<{ modelValue: string | null; filter?: (a: AccountOut) => boolean; testid?: string; disabled?: boolean }>(),
  { filter: undefined, testid: "account-picker", disabled: false },
);
const emit = defineEmits<{ "update:modelValue": [value: string | null]; pick: [account: AccountOut | null] }>();

const all = shallowRef<AccountOut[]>([]);
const q = ref("");
const failed = ref(false);
const loaded = ref(false);

async function load(): Promise<void> {
  try {
    all.value = await loadChart();
    failed.value = false;
  } catch {
    failed.value = true;
    all.value = [];
  } finally {
    loaded.value = true;
  }
}
onMounted(() => void load());

const usable = computed(() => all.value.filter((a) => a.postable && !a.archived && (!props.filter || props.filter(a))));
const shown = computed(() => usable.value.filter((a) => matchesAccount(a, q.value)));
const selected = computed(() => all.value.find((a) => a.id === props.modelValue) ?? null);

function choose(a: AccountOut): void {
  if (props.disabled) return;
  emit("update:modelValue", a.id);
  emit("pick", a);
}
</script>

<template>
  <div class="acc-picker" :data-testid="testid">
    <p v-if="selected" class="acc-picker__current" :data-testid="`${testid}-current`">
      目前選擇：<strong>{{ accountText(selected) }}</strong>
    </p>
    <input
      v-model="q"
      type="search"
      maxlength="60"
      placeholder="輸入代碼或名稱搜尋"
      aria-label="搜尋科目"
      :disabled="disabled"
      :data-testid="`${testid}-q`"
    />
    <ul class="acc-picker__list" role="listbox" aria-label="科目">
      <li v-for="a in shown" :key="a.id" role="option" :aria-selected="a.id === modelValue">
        <button
          type="button"
          class="acc-picker__opt"
          :class="{ 'is-selected': a.id === modelValue }"
          :disabled="disabled"
          :data-testid="`${testid}-opt-${a.code}`"
          @click="choose(a)"
        >
          <span class="acc-picker__name">{{ accountText(a) }}</span>
          <span v-if="a.explanation" class="acc-picker__why">{{ a.explanation }}</span>
        </button>
      </li>
    </ul>
    <p v-if="loaded && !failed && shown.length === 0" class="acc-picker__hint">找不到符合的科目。</p>
    <p v-if="failed" class="acc-picker__hint" role="alert">讀不到科目表，請確認權限或稍後再試。</p>
  </div>
</template>

<style scoped>
.acc-picker {
  display: grid;
  gap: 6px;
}
.acc-picker__current {
  margin: 0;
  font-size: 0.9rem;
}
.acc-picker__list {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: 280px;
  overflow-y: auto;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.acc-picker__opt {
  display: grid;
  gap: 2px;
  width: 100%;
  min-height: var(--control-h);
  padding: 6px 10px;
  text-align: left;
  background: transparent;
  color: var(--ink);
  border: 0;
  border-bottom: 1px solid var(--line);
  cursor: pointer;
  font: inherit;
}
.acc-picker__opt:hover,
.acc-picker__opt:focus-visible {
  background: color-mix(in srgb, var(--accent) 8%, transparent);
}
.acc-picker__opt.is-selected {
  background: color-mix(in srgb, var(--accent) 18%, transparent);
}
.acc-picker__why {
  font-size: 0.82rem;
  color: var(--ink-dim);
}
.acc-picker__hint {
  margin: 0;
  font-size: 0.85rem;
  color: var(--ink-dim);
}
</style>
