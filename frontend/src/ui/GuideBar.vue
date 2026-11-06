<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { getMode } from "../api/client";
import type { Guide, GuideStepView } from "../api/types";
import { downloadFile } from "../lib/download";
import { completionHeading, setupOnly, stepPosition } from "../lib/guide";
import { GUIDE_HOME, useGuideStore } from "../stores/guide";
import { ICONS } from "./icons";
import { onStepPage, useGuidePath } from "./useGuidePath";

/**
 * 提示列：引導模式下放在操作頁主內容上方。
 * - 在目前步驟的頁面：「第 N 步／共 M 步：〈標題〉」加一句說明。
 * - 剛完成的步驟頁面：出現「前往下一步」。
 * - 其他頁面：「回到第 N 步」。
 * - 兩段走完後引導自動解鎖：完整模式下若有尚未關閉的完成卡片，在首頁以外的頁面顯示完成訊息，
 *   連到工作總覽查看完成卡片（例如在銷售頁出貨後解鎖）。
 * 760px 以下只有一行標題加一個按鈕，說明預設收合。
 * 正式模式：步驟連到 `/erp/...` 等正式頁面；步驟附範例檔時（門市銷售匯入）多一個「下載範例檔」。
 * 正式模式：換頁時重新讀取引導狀態（背景作業完成的步驟要靠換頁讀到）；剛因寫入讀過就略過。
 */
const guide = useGuideStore();
const route = useRoute();
const stepPath = useGuidePath();
const production = getMode() === "production";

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
  return guide.guide ? stepPosition(guide.guide, step) : { n: 0, m: 0 };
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
  /** 目前步驟附帶的範例檔下載網址 */
  sample?: string;
}

/** 使用者在這一頁上正在做的步驟（提示列顯示過的 current）；完成後據此出現「前往下一步」。 */
const working = ref<{ id: string; path: string } | null>(null);

const view = computed<BarView | null>(() => {
  const g = guide.guide;
  if (route.path === GUIDE_HOME) return null;
  const done = guide.completion;
  if (!guide.active && done) {
    return {
      key: "completed",
      heading: done.heading,
      body: production ? "完整功能已經開啟；回到首頁看看常用功能。" : "完整功能已經開啟，左側選單已恢復；到工作總覽查看完成摘要與模擬報表。",
      action: { label: "前往工作總覽", to: GUIDE_HOME, testid: "guide-bar-home" },
    };
  }
  if (!g || !guide.active) return null;
  const current = guide.currentStep;
  const currentPath = current ? stepPath(current) : GUIDE_HOME;

  if (current && onStepPage(currentPath, route.path)) {
    return {
      key: `current:${current.id}`,
      heading: heading(current),
      body: current.body,
      action: { label: "查看引導進度", to: GUIDE_HOME, testid: "guide-bar-home" },
      sample: current.sample,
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
    heading: completionHeading(g),
    body: nextStageText(g),
    action: { label: "回到引導首頁", to: GUIDE_HOME, testid: "guide-bar-home" },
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

function nextStageText(g: Guide): string {
  if (g.stage === "choose") return "回到引導首頁，選擇要先練習的業務流程。";
  if (setupOnly(g)) return "這個工作區沒有可練習的業務流程，正在自動開啟完整功能。";
  return "引導步驟都完成了，正在自動開啟完整功能。";
}

// 正式模式：換頁時重新讀取引導狀態（背景作業完成的步驟不經過 store.run）。寫入成功後 workspace
// store 已經讀過一次，緊接著的換頁由 `refreshOnNavigate` 略過，不重複讀取。
if (production) {
  watch(
    () => route.path,
    (path, before) => {
      if (before !== undefined && path !== before && guide.guide) void guide.refreshOnNavigate();
    },
  );
}

const sampleError = ref("");
async function downloadSample(url: string): Promise<void> {
  sampleError.value = (await downloadFile(url, "門市銷售範例.csv")) ?? "";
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
    <p id="guide-bar-body" class="guide-bar__body" data-testid="guide-body" :hidden="!expanded">
      {{ view.body }}
      <button v-if="view.sample" type="button" class="btn btn--ghost btn--sm" data-testid="guide-sample" @click="downloadSample(view.sample)">下載範例檔</button>
    </p>
    <p v-if="sampleError" class="guide-bar__body" role="alert">{{ sampleError }}</p>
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
