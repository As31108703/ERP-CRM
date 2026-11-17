<script setup lang="ts">
import { computed, ref } from "vue";
import type { DocOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import DocVouchersPanel from "../../accounting/production/DocVouchersPanel.vue";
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

/**
 * 有會計模組與 `accounting:read` 時，「更多」裡列出這張單據產生的傳票；沒有權限就不顯示也不讀取。
 * 第一次展開「更多」才讀取，收合時不多打請求。
 */
const store = useWorkspaceStore();
const showVouchers = computed(() => {
  const view = store.companyView;
  return Boolean(props.doc.id) && !!view && view.modules.includes("accounting") && view.permissions.includes("accounting:read");
});
const moreOpened = ref(false);
function onToggle(e: Event): void {
  if ((e.target as HTMLDetailsElement).open) moreOpened.value = true;
}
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
    <details v-if="$slots.more || showVouchers" class="erp-doc__more" data-testid="doc-more" @toggle="onToggle">
      <summary>更多</summary>
      <slot name="more" />
      <DocVouchersPanel v-if="showVouchers && moreOpened" :doc-kind="doc.kind" :doc-id="doc.id" />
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
