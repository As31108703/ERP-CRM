<script setup lang="ts">
import { computed } from "vue";
import type { DocOut } from "../../../api/types";
import DocFlowBar from "./DocFlowBar.vue";
import { statusText } from "./docStatus";
import { UNSUPPORTED_HINT } from "./docConfig";
import "./erp.css";

/**
 * 單據頁骨架：單號、狀態、流程列；右下唯一的主要按鈕取自後端的 `next_action`。
 * 沒有 `next_action` 時，頁面可以給一個替代的主要按鈕（`fallback`，例如工單的第一個建立動作）；
 * `unsupported` 時按鈕照樣出現但不能按（這個畫面還不會建立那種單據）。
 */
const props = defineProps<{ doc: DocOut; title: string; busy?: boolean; fallback?: { label: string; unsupported?: boolean } | null }>();
const emit = defineEmits<{ action: [verb: string]; fallback: [] }>();

const status = computed(() => statusText(props.doc));
</script>

<template>
  <section class="erp-doc" :data-testid="`doc-${doc.kind}`">
    <header class="erp-doc__head">
      <h1 class="ppage__section-title">{{ title }}</h1>
      <span class="erp-doc__no num">{{ doc.doc_no }}</span>
      <span class="badge" data-testid="doc-status">{{ status }}</span>
    </header>
    <DocFlowBar :flow="doc.flow" />
    <slot name="header" />
    <details v-if="$slots.more" class="erp-doc__more">
      <summary>更多</summary>
      <slot name="more" />
    </details>
    <slot name="lines" />
    <footer v-if="doc.next_action" class="erp-doc__foot">
      <button type="button" class="btn btn--primary" :disabled="busy" data-testid="doc-primary" @click="emit('action', doc.next_action!.verb)">
        {{ doc.next_action.label }}
      </button>
    </footer>
    <footer v-else-if="fallback" class="erp-doc__foot">
      <button type="button" class="btn btn--primary" :disabled="busy || fallback.unsupported" :title="fallback.unsupported ? UNSUPPORTED_HINT : undefined" data-testid="doc-primary" @click="emit('fallback')">
        {{ fallback.label }}
      </button>
    </footer>
  </section>
</template>
