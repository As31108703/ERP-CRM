<script setup lang="ts">
import { ref, watch } from "vue";
import { get } from "../../../api/client";
import type { ItemOut, Page } from "../../../api/types";
import { authErrorMessage } from "../../../lib/authErrors";
import { matchItems } from "./docApi";
import "./erp.css";

/**
 * 商品選擇：輸入編號、條碼或名稱搜尋（後端 `q`）。條碼槍輸入（全數字）按 Enter 時，
 * 以編號或條碼完全相符直接選取（一次批次查詢）。
 */
const props = defineProps<{ modelValue: string | null; label?: string; text?: string }>();
const emit = defineEmits<{ "update:modelValue": [id: string | null]; select: [item: { id: string; text: string } | null] }>();

const q = ref(props.text ?? "");
const results = ref<ItemOut[]>([]);
const error = ref("");
let timer: ReturnType<typeof setTimeout> | null = null;
let seq = 0;

watch(() => props.text, (t) => { if (t !== undefined && t !== q.value) q.value = t; });

function choose(id: string, text: string): void {
  q.value = text;
  results.value = [];
  error.value = "";
  emit("update:modelValue", id);
  emit("select", { id, text });
}

function onInput(): void {
  error.value = "";
  if (props.modelValue) {
    emit("update:modelValue", null);
    emit("select", null);
  }
  if (timer) clearTimeout(timer);
  const text = q.value.trim();
  if (!text) {
    results.value = [];
    return;
  }
  timer = setTimeout(() => void search(text), 200);
}

async function search(text: string): Promise<void> {
  const mine = ++seq;
  try {
    const page = await get<Page<ItemOut>>(`/api/v1/inventory/items?q=${encodeURIComponent(text)}&limit=10`);
    if (mine === seq) results.value = page.items.filter((i) => !i.archived_at);
  } catch (err) {
    if (mine === seq) error.value = authErrorMessage(err);
  }
}

async function onEnter(): Promise<void> {
  const text = q.value.trim();
  if (!text) return;
  if (timer) clearTimeout(timer);
  error.value = "";
  // 先以編號或條碼完全相符直接選取（條碼槍輸入）；沒有相符的再顯示搜尋結果讓使用者自己挑
  try {
    const hit = (await matchItems([text]))[text];
    if (hit && !hit.archived) return choose(hit.item_id, text);
    if (hit) {
      error.value = "這個商品已經封存，不能選用。";
      return;
    }
  } catch (err) {
    error.value = authErrorMessage(err);
    return;
  }
  await search(text);
  if (!results.value.length && !error.value) error.value = "找不到符合的商品，請確認編號、條碼或名稱。";
}
</script>

<template>
  <div class="erp-picker">
    <input
      v-model="q"
      type="text"
      maxlength="100"
      :aria-label="label ?? '商品'"
      placeholder="輸入編號、條碼或名稱"
      data-testid="picker-input"
      @input="onInput"
      @keydown.enter.prevent="onEnter"
    />
    <ul v-if="results.length" class="erp-picker__list" data-testid="picker-results">
      <li v-for="r in results" :key="r.id">
        <button type="button" @click="choose(r.id, `${r.code} ${r.name}`)">{{ r.code }} {{ r.name }}</button>
      </li>
    </ul>
    <p v-if="error" class="erp-line__hint" role="alert" data-testid="picker-error">{{ error }}</p>
  </div>
</template>
