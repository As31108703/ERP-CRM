<script setup lang="ts">
import type { ChnAttentionText } from "../../../api/types";

/** 待處理的三段說明「問題 → 原因 → 怎麼修」，文字全部來自後端（`attention_text`）。 */
defineProps<{ text: ChnAttentionText }>();
</script>

<template>
  <dl class="chn-att" data-testid="attention-text">
    <dt>問題</dt>
    <dd data-testid="attention-problem">{{ text.problem }}</dd>
    <dt>原因</dt>
    <dd data-testid="attention-reason">{{ text.reason }}</dd>
    <dt>怎麼修</dt>
    <dd data-testid="attention-fix">{{ text.fix }}</dd>
  </dl>
</template>

<style scoped>
.chn-att {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 4px 12px;
  margin: 0;
}
.chn-att dt {
  color: var(--ink-dim);
  font-size: 0.85rem;
}
.chn-att dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.chn-att dd:first-of-type {
  font-weight: 600;
}
@media (max-width: 760px) {
  .chn-att {
    grid-template-columns: 1fr;
    gap: 0;
  }
  .chn-att dd {
    margin-bottom: 6px;
  }
}
</style>
