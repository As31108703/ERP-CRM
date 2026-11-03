<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { Guide, GuideStepView } from "../api/types";
import { GUIDE_HOME, useGuideStore } from "../stores/guide";
import { ICONS } from "./icons";

/**
 * 提示列：引導模式下放在操作頁主內容上方。
 * - 在目前步驟的頁面：「第 N 步／共 M 步：〈標題〉」加一句說明。
 * - 剛完成的步驟頁面：出現「前往下一步」。
 * - 其他頁面：「回到第 N 步」。
 * 760px 以下只有一行標題加一個按鈕，說明預設收合。
 */
const guide = useGuideStore();
const route = useRoute();

const MOBILE_QUERY = "(max-width: 759.98px)";
const media = typeof window !== "undefined" && typeof window.matchMedia === "function" ? window.matchMedia(MOBILE_QUERY) : null;
const expanded = ref(!media?.matches);
function onMedia(e: { matches: boolean }): void {
  expanded.value = !e.matches;
}
media?.addEventListener?.("change", onMedia);
onBeforeUnmount(() => media?.removeEventListener?.("change", onMedia));

/** 在所屬段落內的位置：N 與 M 依當前段落計算。 */
function position(step: GuideStepView): { n: number; m: number } {
  const same = (guide.guide?.steps ?? []).filter((s) => s.stage === step.stage);
  return { n: same.findIndex((s) => s.id === step.id) + 1, m: same.length };
}

function heading(step: GuideStepView): string {
  const { n, m } = position(step);
  return `第 ${n} 步／共 ${m} 步：${step.title}`;
}

interface BarView {
  key: string;
  heading: string;
  body: string;
  action: { label: string; to: string; testid: string };
}

/** 使用者在這一頁上正在做的步驟（提示列顯示過的 current）；完成後據此出現「前往下一步」。 */
const working = ref<{ id: string; path: string } | null>(null);

const view = computed<BarView | null>(() => {
  const g = guide.guide;
  if (!g || !guide.active || route.path === GUIDE_HOME) return null;
  const current = guide.currentStep;
  const currentPath = current ? guide.stepPath(current) : GUIDE_HOME;

  if (current && currentPath === route.path) {
    return {
      key: `current:${current.id}`,
      heading: heading(current),
      body: current.body,
      action: { label: "查看引導進度", to: GUIDE_HOME, testid: "guide-home" },
    };
  }
  const finished = working.value?.path === route.path ? g.steps.find((s) => s.id === working.value?.id && s.done) : undefined;
  if (finished) {
    return {
      key: `done:${finished.id}`,
      heading: `已完成 ${heading(finished)}`,
      body: current ? `下一步：${current.title}` : nextStageText(g),
      action: { label: "前往下一步", to: currentPath, testid: "guide-next" },
    };
  }
  if (current) {
    const { n } = position(current);
    return {
      key: `away:${current.id}`,
      heading: `目前在 ${heading(current)}`,
      body: current.body,
      action: { label: `回到第 ${n} 步`, to: currentPath, testid: "guide-return" },
    };
  }
  return {
    key: `stage:${g.stage}`,
    heading: setupOnly(g) ? "開店設定完成" : "你完成了一筆完整交易",
    body: nextStageText(g),
    action: { label: "回到引導首頁", to: GUIDE_HOME, testid: "guide-home" },
  };
});

// 記下這一頁正在做的步驟；離開這一頁就不再算「剛完成」。
watch(
  () => [view.value?.key, route.path] as const,
  ([key, path]) => {
    if (key?.startsWith("current:")) working.value = { id: key.slice("current:".length), path };
    else if (working.value && working.value.path !== path) working.value = null;
  },
  { immediate: true },
);

/**
 * 只完成了開店設定（還沒有跑過任何業務流程）：選流程階段，或沒有可用流程而直接 done
 * （後端此時 flow 為 null、flow_total 為 0）。依資料判斷，不看文案。
 */
function setupOnly(g: Guide): boolean {
  return g.stage === "choose" || (g.stage === "done" && (g.flow === null || g.flow_total === 0));
}

function nextStageText(g: Guide): string {
  if (g.stage === "choose") return "回到引導首頁，選擇要先練習的業務流程。";
  if (setupOnly(g)) return "這個工作區沒有可練習的業務流程，回到引導首頁即可開啟完整功能。";
  return "回到引導首頁，結束引導並開啟完整功能。";
}

// 手機上換了步驟或頁面時，維持收合，只露出一行標題。
watch(
  () => view.value?.key,
  () => {
    if (media?.matches) expanded.value = false;
  },
);
</script>

<template>
  <section v-if="view" class="guide-bar" aria-label="新手引導提示" data-testid="guide-bar">
    <button
      type="button"
      class="guide-bar__toggle"
      data-testid="guide-toggle"
      :aria-expanded="expanded ? 'true' : 'false'"
      aria-controls="guide-bar-body"
      @click="expanded = !expanded"
    >
      <span class="guide-bar__tag num" aria-hidden="true">GUIDE</span>
      <span class="guide-bar__title">{{ view.heading }}</span>
      <svg class="guide-bar__chevron" :class="{ 'is-open': expanded }" viewBox="0 0 24 24" aria-hidden="true">
        <path :d="ICONS.chevron" />
      </svg>
    </button>
    <RouterLink :to="view.action.to" class="btn btn--primary btn--sm guide-bar__action" :data-testid="view.action.testid">
      {{ view.action.label }}
    </RouterLink>
    <p id="guide-bar-body" class="guide-bar__body" data-testid="guide-body" :hidden="!expanded">{{ view.body }}</p>
  </section>
</template>

<style scoped>
.guide-bar {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 4px 12px;
  margin-bottom: var(--gap);
  padding: 8px 12px;
  background: linear-gradient(90deg, color-mix(in srgb, var(--accent) 12%, var(--surface)), var(--surface));
  border: 1px solid color-mix(in srgb, var(--accent) 40%, var(--line));
  border-left: 3px solid var(--accent);
  border-radius: var(--radius-sm);
}
.guide-bar__toggle {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  min-height: var(--control-h);
  padding: 0;
  color: var(--ink);
  font: inherit;
  font-weight: 600;
  text-align: left;
  background: none;
  border: 0;
  cursor: pointer;
}
.guide-bar__tag {
  flex-shrink: 0;
  font-size: 0.7rem;
  letter-spacing: 0.2em;
  color: var(--accent);
}
.guide-bar__title {
  min-width: 0;
  overflow-wrap: anywhere;
}
.guide-bar__chevron {
  flex-shrink: 0;
  width: 16px;
  height: 16px;
  fill: none;
  stroke: var(--ink-dim);
  stroke-width: 2;
  stroke-linecap: round;
  stroke-linejoin: round;
  transition: transform var(--motion-fast);
}
.guide-bar__chevron.is-open {
  transform: rotate(180deg);
}
.guide-bar__action {
  white-space: nowrap;
  text-decoration: none;
}
.guide-bar__body[hidden] {
  display: none;
}
.guide-bar__body {
  grid-column: 1 / -1;
  margin: 0;
  color: var(--ink-dim);
}

/* 手機寬度：一行標題加一個按鈕，說明收合 */
@media (max-width: 759.98px) {
  .guide-bar {
    padding: 6px 10px;
    gap: 4px 8px;
  }
  .guide-bar__tag {
    display: none;
  }
  .guide-bar__title {
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
    overflow-wrap: normal;
  }
}
</style>
