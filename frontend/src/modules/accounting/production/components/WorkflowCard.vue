<script setup lang="ts">
import { computed } from "vue";
import { RouterLink, useRouter } from "vue-router";
import type { CloseReason, WorkflowStep } from "../../../../api/types";
import { docListPath } from "../../../shared/production/routes";
import StepProgress from "../../../../ui/StepProgress.vue";
import { inAppPath as inApp } from "./links";

/**
 * 工作流程卡片（月結、營業稅、年結、開帳）：上方是步驟進度，下面每一步說明「為什麼要做」、
 * 目前狀態（後端一律給的 `status_label`）與狀況說明（`summary`）；沒完成的步驟有「去處理」按鈕，導向後端給的 `fix.to`。
 * 後端給了 `reasons`（例如月結沒通過的原因）時逐條列出，有站內連結的可以點過去處理；
 * 只帶單據種類（`kind`）的原因連到那種單據的清單頁。
 */
const props = withDefaults(defineProps<{ title: string; steps: WorkflowStep[]; testid?: string }>(), { testid: "workflow" });
const router = useRouter();

/** 目前步驟：第一個還沒完成的必要步驟；全部完成時停在最後。 */
const current = computed(() => {
  const i = props.steps.findIndex((s) => s.status !== "done" && s.required);
  if (i >= 0) return i;
  const j = props.steps.findIndex((s) => s.status !== "done");
  return j >= 0 ? j : props.steps.length;
});
const failedAt = computed(() => {
  const i = props.steps.findIndex((s) => s.status === "blocked");
  return i >= 0 ? i : null;
});

/** 原因的連結：後端給的 `link`；沒有時依單據種類連到清單頁（例如業務草稿）。 */
function reasonLink(r: CloseReason): string | null {
  return inApp(r.link) ?? docListPath(r.kind);
}

function go(step: WorkflowStep): void {
  if (step.fix?.to) void router.push(step.fix.to);
}
</script>

<template>
  <section class="acc-wf" :data-testid="testid">
    <h2 class="acc-wf__title">{{ title }}</h2>
    <StepProgress :steps="steps.map((s) => s.title)" :current="current" :failed-at="failedAt" :label="title" />
    <ol class="acc-wf__list">
      <li v-for="(s, i) in steps" :key="s.key" class="acc-wf__step" :class="`is-${s.status}`" :data-testid="`${testid}-step-${s.key}`">
        <div class="acc-wf__head">
          <span class="acc-wf__no num" aria-hidden="true">{{ i + 1 }}</span>
          <h3 class="acc-wf__step-title">{{ s.title }}</h3>
          <span v-if="!s.required" class="acc-wf__tag">可略過</span>
          <span class="acc-wf__status"><span class="acc-wf__why-label">目前狀態：</span><span :data-testid="`${testid}-status-${s.key}`">{{ s.status_label }}</span></span>
        </div>
        <p class="acc-wf__why" :data-testid="`${testid}-why-${s.key}`"><span class="acc-wf__why-label">為什麼要做：</span>{{ s.why }}</p>
        <p v-if="s.summary" class="acc-wf__summary">{{ s.summary }}</p>
        <ul v-if="s.reasons?.length" class="acc-wf__reasons" :data-testid="`${testid}-reasons-${s.key}`">
          <li v-for="(r, j) in s.reasons" :key="j">
            <RouterLink v-if="reasonLink(r)" :to="reasonLink(r)!" class="acc-wf__link">{{ r.text }}</RouterLink>
            <span v-else>{{ r.text }}</span>
          </li>
        </ul>
        <div v-if="s.fix && s.status !== 'done'" class="acc-wf__actions">
          <button
            type="button"
            class="btn btn--sm"
            :class="{ 'btn--primary': s.status === 'blocked' }"
            :data-testid="`${testid}-fix-${s.key}`"
            @click="go(s)"
          >
            去處理：{{ s.fix.label }}
          </button>
        </div>
        <slot name="step" :step="s" />
      </li>
    </ol>
  </section>
</template>

<style scoped>
.acc-wf {
  display: grid;
  gap: 14px;
  padding: var(--pad);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.acc-wf__title {
  margin: 0;
  font-size: 1.1rem;
}
.acc-wf__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 10px;
}
.acc-wf__step {
  display: grid;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-left: 3px solid var(--line-strong);
  border-radius: var(--radius-sm);
}
.acc-wf__step.is-done {
  border-left-color: var(--ok);
}
.acc-wf__step.is-blocked {
  border-left-color: var(--danger);
}
.acc-wf__step.is-warn {
  border-left-color: var(--warn);
}
.acc-wf__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px 10px;
}
.acc-wf__no {
  color: var(--ink-faint);
}
.acc-wf__step-title {
  margin: 0;
  font-size: 1rem;
}
.acc-wf__tag,
.acc-wf__status {
  font-size: 0.8rem;
  color: var(--ink-dim);
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 0 8px;
}
.acc-wf__why,
.acc-wf__summary {
  margin: 0;
  overflow-wrap: anywhere;
}
.acc-wf__why {
  color: var(--ink-dim);
  font-size: 0.9rem;
}
.acc-wf__why-label {
  color: var(--ink-faint);
}
.acc-wf__reasons {
  margin: 0;
  padding-left: 1.2em;
  display: grid;
  gap: 2px;
  overflow-wrap: anywhere;
}
.acc-wf__link {
  color: var(--accent);
}
.acc-wf__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
</style>
