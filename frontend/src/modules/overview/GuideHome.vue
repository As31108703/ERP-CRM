<script setup lang="ts">
import { computed, nextTick, ref } from "vue";
import { RouterLink } from "vue-router";
import type { Guide } from "../../api/types";
import { completionHeading, SETUP_COMPLETE, setupFinished, setupOnly, stepPosition } from "../../lib/guide";
import { modulePath } from "../../lib/records";
import { GUIDE_HOME, useGuideStore } from "../../stores/guide";
import { useWorkspaceStore } from "../../stores/workspace";
import HudPanel from "../../ui/HudPanel.vue";
import StepProgress from "../../ui/StepProgress.vue";
import FlowPicker from "./FlowPicker.vue";

/**
 * 引導首頁（引導模式下取代工作總覽）：只放一條段落進度，加上眼前這一件事——
 * 目前步驟卡片、選流程，或結束卡片。兩段都走完後自動解鎖（設計 §5.4），
 * 其他首頁區塊解鎖後才出現（設計 §6）；完成卡片改由完整首頁顯示一次。
 */
const store = useWorkspaceStore();
const guide = useGuideStore();

const ws = computed(() => store.view?.workspace ?? null);
const g = computed<Guide | null>(() => guide.guide);

/** 進度條顯示哪一段：選流程或沒有流程時停在開店設定；流程段或跑完流程顯示所選流程。 */
const progress = computed(() => {
  const v = g.value;
  if (!v) return null;
  const inFlow = v.stage === "flow" || (v.stage === "done" && !setupOnly(v));
  const stage = inFlow ? "flow" : "setup";
  const steps = v.steps.filter((s) => s.stage === stage);
  if (!steps.length) return null;
  const stageName = inFlow ? (v.available_flows.find((f) => f.id === v.flow)?.title ?? "業務流程") : "開店設定";
  // StepProgress 在標籤後顯示「已完成數／總數」；標明是已完成，避免與步驟卡片的「第 n 步」混淆。
  const label = `${stageName}・已完成`;
  const at = steps.findIndex((s) => s.id === v.current);
  return { label, titles: steps.map((s) => s.title), current: at >= 0 ? at : steps.length };
});

const step = computed(() => {
  const v = g.value;
  const current = guide.currentStep;
  if (!v || !current || (v.stage !== "setup" && v.stage !== "flow")) return null;
  const { n, m } = stepPosition(v, current);
  const path = guide.stepPath(current);
  return { ...current, n, m, path: path === GUIDE_HOME ? null : path };
});

const setupComplete = computed(() => (g.value ? setupFinished(g.value) : false));
const stepCard = ref<HTMLElement | null>(null);
const reportsPath = modulePath("reports");

async function focusHeading(): Promise<void> {
  await nextTick();
  document.getElementById("workspace-overview-heading")?.focus();
}

/** 自動解鎖失敗時（例如網路中斷）才出現的重試；成功後整頁換成完整首頁與完成卡片。 */
async function retryFinish(): Promise<void> {
  if (await guide.finish()) await focusHeading();
}

/** 選定流程後 FlowPicker 會卸載：把焦點移到新出現的步驟卡片（沒有時移到頁首），不讓焦點掉回 body。 */
async function choose(id: string): Promise<void> {
  if (!(await guide.chooseFlow(id))) return;
  await nextTick();
  if (stepCard.value) stepCard.value.focus();
  else document.getElementById("workspace-overview-heading")?.focus();
}

async function skip(): Promise<void> {
  if (await guide.skip()) await focusHeading();
}
</script>

<template>
  <div v-if="ws && g" class="gh" data-testid="guide-home">
    <header class="gh__head">
      <p class="gh__code num" aria-hidden="true">BRIDGE · GUIDE · {{ g.stage.toUpperCase() }}</p>
      <h1 id="workspace-overview-heading" class="gh__title" tabindex="-1">{{ ws.company_name }}</h1>
      <p class="gh__sub">新手引導：一次只做一件事，照順序完成全部步驟後會自動開啟完整功能。</p>
    </header>

    <!-- 段落狀態：選流程、完成步驟後的變化以 polite 宣告 -->
    <div class="gh__status" aria-live="polite" data-testid="guide-status">
      <p v-if="setupComplete" class="gh__milestone" data-testid="guide-setup-complete">
        <span class="gh__check" aria-hidden="true">✓</span>{{ SETUP_COMPLETE }}
      </p>

      <StepProgress
        v-if="progress"
        class="gh__progress"
        :steps="progress.titles"
        :current="progress.current"
        :label="progress.label"
        data-testid="guide-progress"
      />
    </div>

    <div v-if="step" ref="stepCard" class="gh__focus" tabindex="-1">
      <HudPanel
        tone="accent"
        :title="step.title"
        :eyebrow="`第 ${step.n} 步／共 ${step.m} 步`"
        code="NOW"
        data-testid="guide-step-card"
      >
        <p class="gh__body">{{ step.body }}</p>
        <RouterLink v-if="step.path" :to="step.path" class="btn btn--primary gh__go" data-testid="guide-step-go">前往這一步 →</RouterLink>
        <p v-else class="gh__hint" data-testid="guide-step-hint">
          這一步沒有對應的操作頁面，可能是需要的模組尚未啟用；可以跳過引導，直接使用完整功能。
        </p>
      </HudPanel>
    </div>

    <FlowPicker v-else-if="g.stage === 'choose'" :flows="g.available_flows" :busy="guide.busy" @choose="choose" />

    <HudPanel v-else-if="g.stage === 'done'" tone="accent" :title="completionHeading(g)" eyebrow="引導完成" code="DONE" data-testid="guide-finish">
      <p class="gh__body">
        {{
          setupOnly(g)
            ? "這個工作區沒有可練習的業務流程，開店設定完成後就會開啟完整功能。"
            : "剛才的每一步都是在真正的操作頁面完成的，結果已經反映在模擬報表上。"
        }}
      </p>
      <p class="gh__hint" data-testid="guide-finish-status">
        {{ guide.error ? "完整功能尚未開啟，可以重試。" : "正在開啟完整功能…" }}
      </p>
      <div class="gh__actions">
        <RouterLink :to="reportsPath" class="btn" data-testid="guide-reports">查看模擬報表</RouterLink>
        <button
          v-if="guide.error"
          type="button"
          class="btn btn--primary"
          data-testid="guide-finish-retry"
          :disabled="guide.busy"
          @click="retryFinish"
        >
          {{ guide.busy ? "處理中…" : "重試開啟完整功能" }}
        </button>
      </div>
    </HudPanel>

    <p v-if="guide.error" class="gh__error" role="alert" data-testid="guide-error">{{ guide.error }}</p>

    <div v-if="g.stage !== 'done'" class="gh__skip">
      <button type="button" class="btn btn--ghost btn--sm" data-testid="guide-skip" :disabled="guide.busy" @click="skip">
        跳過引導，直接使用完整功能
      </button>
      <span class="gh__hint">之後可以在「設定與資料」重新開啟引導。</span>
    </div>
  </div>
</template>

<style scoped>
.gh {
  display: grid;
  gap: calc(var(--gap) * 1.5);
  max-width: 880px;
}
.gh__code {
  margin: 0;
  font-size: 0.72rem;
  letter-spacing: 0.18em;
  color: var(--accent);
}
.gh__title {
  margin: 2px 0 4px;
  font-family: var(--font-display);
  font-size: 1.6rem;
  letter-spacing: 0.04em;
  outline: none;
  overflow-wrap: anywhere;
}
.gh__sub {
  margin: 0;
  color: var(--ink-dim);
}
.gh__status {
  display: grid;
  gap: calc(var(--gap) * 1.5);
}
.gh__focus {
  outline: none;
}
.gh__focus:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 4px;
}
.gh__milestone {
  margin: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 600;
  color: var(--ok);
}
.gh__check {
  display: inline-grid;
  place-items: center;
  width: 22px;
  height: 22px;
  color: var(--accent-ink);
  background: var(--accent);
  clip-path: polygon(50% 0, 100% 50%, 50% 100%, 0 50%);
  font-size: 0.75rem;
}
.gh__body {
  margin: 0 0 14px;
  overflow-wrap: anywhere;
}
.gh__go {
  text-decoration: none;
}
.gh__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.gh__actions .btn {
  text-decoration: none;
}
.gh__error {
  margin: 0;
  color: var(--danger);
}
.gh__skip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
}
.gh__hint {
  font-size: 0.82rem;
  color: var(--ink-faint);
}

@media (max-width: 759.98px) {
  .gh__title {
    font-size: 1.3rem;
  }
  .gh__go,
  .gh__actions .btn {
    width: 100%;
    justify-content: center;
  }
}
</style>
