<script setup lang="ts">
import { computed } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { useLicenseStore } from "../stores/license";
import { useWorkspaceStore } from "../stores/workspace";

/**
 * 自架版的授權提示（頂端）：過期寬限期（`grace`）每個人都看到紅色的「授權已過期，N 天後轉為唯讀」；
 * 到期前 30 天起（`warning`）只有老闆與會計看到剩餘天數（後端的 `remind`）。句子照登後端的 `message`。
 * 老闆（`license:manage`）另有「前往系統授權」；已經在那一頁時不顯示。
 */
const license = useLicenseStore();
const store = useWorkspaceStore();
const route = useRoute();
const band = computed(() => license.band);
const link = computed(() => (store.companyView?.permissions ?? []).includes("license:manage") && route.name !== "company-license");
</script>

<template>
  <section v-if="band" class="lband" :class="`lband--${band.tone}`" role="status" aria-live="polite" data-testid="license-band">
    <span class="lband__tag" aria-hidden="true">授權</span>
    <p class="lband__msg" data-testid="license-band-message">{{ band.message }}</p>
    <RouterLink v-if="link" to="/company/license" class="btn btn--sm lband__link" data-testid="license-band-link">前往系統授權</RouterLink>
  </section>
</template>

<style scoped>
.lband {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin-bottom: var(--gap);
  padding: 10px 14px;
  border-left: 3px solid var(--warn);
  background: color-mix(in srgb, var(--warn) 10%, var(--surface));
  overflow-wrap: anywhere;
}
.lband--danger {
  border-left-color: var(--danger);
  background: color-mix(in srgb, var(--danger) 12%, var(--surface));
}
.lband__tag {
  flex: none;
  padding: 2px 8px;
  border: 1px solid currentColor;
  font-size: 0.75rem;
  letter-spacing: 0.1em;
  color: var(--warn);
}
.lband--danger .lband__tag,
.lband--danger .lband__msg {
  color: var(--danger);
}
.lband__msg {
  flex: 1 1 240px;
  min-width: 0;
  margin: 0;
}
.lband__link {
  flex: none;
}
</style>
