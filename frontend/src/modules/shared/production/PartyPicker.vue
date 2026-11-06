<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { get } from "../../../api/client";
import type { Page } from "../../../api/types";

/**
 * 客戶或供應商的選擇：先列出前幾筆，輸入名稱、編號或統一編號後向後端搜尋（`q`，停止輸入後才送）。
 * 已存的單據沒有出現在搜尋結果時，仍以單據帶回的名稱（`savedLabel`）顯示目前的選擇。
 */
const props = withDefaults(
  defineProps<{ kind: "customer" | "supplier"; modelValue: string; savedLabel?: string | null; disabled?: boolean; testid: string; emptyLabel?: string }>(),
  { savedLabel: null, disabled: false, emptyLabel: "（請選擇）" },
);
const emit = defineEmits<{ "update:modelValue": [value: string]; pick: [option: { value: string; label: string } | null] }>();

interface Opt { value: string; label: string }
const LIMIT = 20;
const DEBOUNCE_MS = 300;
const q = ref("");
const found = ref<Opt[]>([]);
const failed = ref(false);
/** 使用者在這個畫面選過的項目，換搜尋文字後仍留在下拉中。 */
const picked = ref<Opt | null>(null);
let seq = 0;
let timer: ReturnType<typeof setTimeout> | null = null;

function url(text: string): string {
  const p = new URLSearchParams();
  if (props.kind === "customer") p.set("collection", "customers");
  if (text) p.set("q", text);
  p.set("limit", String(LIMIT));
  return props.kind === "customer" ? `/api/v1/crm/records?${p.toString()}` : `/api/v1/purchasing/suppliers?${p.toString()}`;
}

async function search(): Promise<void> {
  if (timer) clearTimeout(timer);
  timer = null;
  const mine = ++seq;
  try {
    const res = await get<Page<{ id: string; name: string; archived_at?: string | null }>>(url(q.value.trim()));
    if (mine !== seq) return;
    failed.value = false;
    found.value = res.items.filter((r) => !r.archived_at).map((r) => ({ value: r.id, label: r.name }));
  } catch {
    if (mine !== seq) return;
    failed.value = true;
    found.value = [];
  }
}

function onInput(text: string): void {
  q.value = text;
  if (timer) clearTimeout(timer);
  timer = setTimeout(() => void search(), DEBOUNCE_MS);
}

const options = computed<Opt[]>(() => {
  const out = [...found.value];
  const current = props.modelValue;
  if (current && !out.some((o) => o.value === current)) {
    const label = picked.value?.value === current ? picked.value.label : props.savedLabel;
    out.unshift({ value: current, label: label || "（目前的選擇）" });
  }
  return out;
});

function onChange(value: string): void {
  const hit = options.value.find((o) => o.value === value) ?? null;
  picked.value = hit;
  emit("update:modelValue", value);
  emit("pick", hit);
}

watch(() => props.kind, () => void search());
onMounted(() => {
  if (!props.disabled) void search();
});
watch(() => props.disabled, (d) => {
  if (!d && found.value.length === 0) void search();
});
onBeforeUnmount(() => {
  if (timer) clearTimeout(timer);
});
</script>

<template>
  <span class="erp-party">
    <input
      v-if="!disabled"
      :value="q"
      type="search"
      maxlength="100"
      :placeholder="kind === 'customer' ? '搜尋客戶名稱、編號或統一編號' : '搜尋供應商名稱、編號或統一編號'"
      :aria-label="kind === 'customer' ? '搜尋客戶' : '搜尋供應商'"
      :data-testid="`${testid}-q`"
      @input="onInput(($event.target as HTMLInputElement).value)"
      @keydown.enter.prevent="search"
    />
    <select :value="modelValue" :disabled="disabled" :data-testid="testid" @change="onChange(($event.target as HTMLSelectElement).value)">
      <option value="">{{ emptyLabel }}</option>
      <option v-for="o in options" :key="o.value" :value="o.value">{{ o.label }}</option>
    </select>
    <span v-if="failed && !disabled" class="field__hint">讀不到{{ kind === "customer" ? "客戶" : "供應商" }}清單，請確認權限或稍後再試。</span>
  </span>
</template>

<style scoped>
.erp-party { display: grid; gap: 4px; }
</style>
