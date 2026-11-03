<script setup lang="ts">
import type { GuideFlowOption } from "../../api/types";
import { moduleLabel } from "../../lib/modules";
import HudPanel from "../../ui/HudPanel.vue";

/** 選流程（第一段完成後）：列出後端提供的 `available_flows`，選定後只走那一條。 */
defineProps<{ flows: GuideFlowOption[]; busy: boolean }>();
const emit = defineEmits<{ choose: [id: string] }>();
</script>

<template>
  <HudPanel tone="accent" title="選一條要先練習的業務流程" eyebrow="第二段：跑一次業務流程" code="FLOW-SEL" data-testid="flow-picker">
    <p class="fp__lead">選定後會照順序帶你在真正的操作頁面完成一筆交易。之後隨時可以在完整模式練習其他流程。</p>
    <ul class="fp__list">
      <li v-for="f in flows" :key="f.id">
        <button type="button" class="fp__option" data-testid="flow-option" :disabled="busy" @click="emit('choose', f.id)">
          <span class="fp__title">{{ f.title }}</span>
          <span class="fp__modules">會用到：{{ f.modules.map(moduleLabel).join("、") }}</span>
        </button>
      </li>
    </ul>
  </HudPanel>
</template>

<style scoped>
.fp__lead {
  margin: 0 0 12px;
  color: var(--ink-dim);
}
.fp__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 10px;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 240px), 1fr));
}
.fp__option {
  display: grid;
  gap: 4px;
  width: 100%;
  min-height: var(--control-h);
  padding: 12px 14px;
  text-align: left;
  color: var(--ink);
  font: inherit;
  background: color-mix(in srgb, var(--surface-2) 70%, transparent);
  border: 1px solid var(--line);
  border-left: 3px solid var(--accent);
  cursor: pointer;
}
.fp__option:hover:not(:disabled),
.fp__option:focus-visible {
  border-color: var(--accent);
  box-shadow: 0 0 12px var(--glow);
}
.fp__option:disabled {
  cursor: progress;
  opacity: 0.6;
}
.fp__title {
  font-weight: 600;
  overflow-wrap: anywhere;
}
.fp__modules {
  font-size: 0.82rem;
  color: var(--ink-dim);
  overflow-wrap: anywhere;
}
</style>
