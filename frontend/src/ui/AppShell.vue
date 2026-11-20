<script setup lang="ts">
import { computed, watch, watchEffect } from "vue";
import { useRoute } from "vue-router";
import { useAuthStore } from "../stores/auth";
import { useLimitsStore } from "../stores/limits";
import { usePreferencesStore } from "../stores/preferences";
import { useWorkspaceStore } from "../stores/workspace";
import CommandBar from "./CommandBar.vue";
import GlobalLoadingBar from "./GlobalLoadingBar.vue";
import GuideBar from "./GuideBar.vue";
import NavRail from "./NavRail.vue";
import ReadOnlyBand from "./ReadOnlyBand.vue";
import SupportBand from "./SupportBand.vue";
// SP6 Task 22：自架版的授權提示與頁尾
import LicenseBand from "./LicenseBand.vue";
import LicenseFooter from "./LicenseFooter.vue";
import { useLicenseStore } from "../stores/license";
// SP6 Task 23：重新同意條款（有待同意的條款時先顯示，主內容暫不顯示）
import LegalAcceptGate from "../modules/legal/LegalAcceptGate.vue";

/**
 * 外殼版面：頂部指令列、左側艦橋導覽軌（760px 以下成為底部列）、主區。
 * 主題試看期間顯示試看列，提醒資料操作已暫停；新手引導模式在主內容上方顯示提示列。
 * 正式模式在主內容上方顯示支援模式色帶與唯讀／用量提示（`/api/v1/limits`，每次讀到公司資料後重讀）。
 */
const emit = defineEmits<{ search: []; "quick-create": [] }>();

const store = useWorkspaceStore();
const prefs = usePreferencesStore();
const route = useRoute();
const auth = useAuthStore();

/** 正式模式登入後（或平台支援人員檢視中）一律用工作台版面（公司資料由 Task 10 的頁面呈現）。 */
const appLayout = computed(() => store.hasWorkspace || (auth.isProduction && (auth.isAuthenticated || auth.isSupport)));

// 公司資料（view）每次讀到新的一份就重讀上限與唯讀狀態（寫入後、換公司後都會重讀 view）
const limits = useLimitsStore();
watch(
  () => store.companyView,
  (view) => {
    if (!auth.isProduction) return;
    // 支援模式不讀：色帶由支援色帶取代，而且每次讀取都會在公司的操作紀錄留下一筆支援人員查看
    if (view && !auth.isSupport) void limits.load();
    else limits.reset();
  },
  { immediate: true },
);

// SP6 Task 22：自架版同時重讀授權狀態（頁尾的「授權給：…」與授權提示）；雲端版、支援模式不讀
const license = useLicenseStore();
const selfHosted = computed(() => auth.isProduction && auth.deployment === "self_hosted" && !auth.isSupport);
watch(
  () => [store.companyView, selfHosted.value] as const,
  ([view, on]) => {
    if (view && on) void license.load();
    else license.reset();
  },
  { immediate: true },
);

const preview = computed(() => prefs.previewThemeDef);

watchEffect(() => {
  const page = typeof route.meta.title === "string" ? route.meta.title : "";
  if (auth.isProduction) {
    document.title = `${auth.activeCompany?.name || store.companyView?.company.name || page || "星軌 ERP-CRM"}｜正式環境`;
    return;
  }
  const ws = store.view?.workspace;
  const head = ws?.company_name || page || "星軌 ERP-CRM";
  document.title = `${head}｜${store.view?.expires_at ? "公開 SIM 試用" : "SIM 自架工作台"}`;
});
</script>

<template>
  <div class="shell" :class="appLayout ? 'app-layout' : 'welcome-layout'">
    <a class="shell__skip" href="#main">跳到主要內容</a>
    <GlobalLoadingBar />
    <CommandBar class="shell__bar" @search="emit('search')" @quick-create="emit('quick-create')" />
    <NavRail class="shell__rail" />
    <main id="main" class="shell__main" tabindex="-1">
      <div v-if="preview" class="shell__preview" role="status" data-testid="design-preview-bar">
        <span class="shell__preview-tag num">PREVIEW</span>
        <span>正在試看「{{ preview.name }}」，資料操作已暫停。按 <kbd>Esc</kbd> 可取消。</span>
        <span class="shell__preview-actions">
          <button type="button" class="btn btn--ghost btn--sm" @click="prefs.cancelPreview()">取消試看</button>
          <button type="button" class="btn btn--primary btn--sm" @click="prefs.applyTheme(preview.id)">套用這個主題</button>
        </span>
      </div>
      <template v-if="auth.isProduction">
        <SupportBand />
        <ReadOnlyBand />
        <LicenseBand v-if="selfHosted" />
        <!-- 條款閘門（或略過後的提示列）與其他狀態色帶排在一起，在引導列與通知之前 -->
        <LegalAcceptGate />
      </template>
      <!-- 閘門擋住主內容時，引導列的下一步也點不到：一起隱藏 -->
      <GuideBar v-if="(store.hasWorkspace || auth.isProduction) && !auth.legalBlocking" />
      <div class="shell__notices"><slot name="notices" /></div>
      <slot v-if="!auth.legalBlocking" />
      <LicenseFooter v-if="selfHosted" />
    </main>
  </div>
</template>

<style scoped>
.shell {
  display: grid;
  grid-template-columns: var(--rail-width) minmax(0, 1fr);
  grid-template-rows: var(--bar-height) minmax(0, 1fr);
  grid-template-areas:
    "bar bar"
    "rail main";
  height: 100dvh;
}
.shell__bar {
  grid-area: bar;
  z-index: 20;
}
.shell__rail {
  grid-area: rail;
  z-index: 10;
}
.shell__main {
  grid-area: main;
  overflow-y: auto;
  padding: calc(var(--pad) * 1.25);
  outline: none;
  scroll-padding-top: var(--pad);
}
.shell__skip {
  position: absolute;
  left: -999px;
  top: 8px;
  z-index: 200;
  padding: 6px 12px;
  background: var(--accent);
  color: var(--accent-ink);
}
.shell__skip:focus {
  left: 8px;
}
.shell__preview {
  position: sticky;
  top: calc(var(--pad) * -1.25);
  z-index: 15;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin: calc(var(--pad) * -1.25) calc(var(--pad) * -1.25) var(--pad);
  padding: 8px calc(var(--pad) * 1.25);
  background: repeating-linear-gradient(
      -45deg,
      color-mix(in srgb, var(--accent-2) 14%, transparent) 0 10px,
      transparent 10px 20px
    ),
    var(--surface);
  border-bottom: 1px solid var(--accent-2);
}
.shell__preview-tag {
  font-size: 0.7rem;
  letter-spacing: 0.2em;
  color: var(--accent-2);
}
.shell__preview-actions {
  margin-left: auto;
  display: flex;
  gap: 8px;
}
.shell__notices {
  display: grid;
  gap: 8px;
  margin-bottom: var(--gap);
}
.shell__notices:empty {
  display: none;
}

@media (max-width: 759.98px) {
  .shell {
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: var(--bar-height) minmax(0, 1fr) auto;
    grid-template-areas:
      "bar"
      "main"
      "rail";
  }
  .shell__main {
    padding: 16px;
  }
  .shell__preview {
    top: -16px;
    margin: -16px -16px 16px;
    padding: 8px 16px;
  }
}
</style>
