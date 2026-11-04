<script setup lang="ts">
import { computed } from "vue";
import type { DocOut } from "../../../api/types";
import DocFlowBar from "./DocFlowBar.vue";
import "./erp.css";

/** 單據頁骨架：單號、狀態、流程列；右下唯一的主要按鈕取自後端的 `next_action`。 */
const props = defineProps<{ doc: DocOut; title: string; busy?: boolean }>();
const emit = defineEmits<{ action: [verb: string] }>();

const STATUS: Record<string, string> = { draft: "草稿", posted: "已過帳", voided: "已作廢" };
const status = computed(() => STATUS[props.doc.status] ?? props.doc.status);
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
  </section>
</template>
