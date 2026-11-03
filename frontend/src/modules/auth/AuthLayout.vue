<script setup lang="ts">
import { watchEffect } from "vue";
import { useRoute } from "vue-router";
import ProductionBadge from "../../ui/ProductionBadge.vue";
import ProductionBand from "../../ui/ProductionBand.vue";

/** 正式模式未登入時的版面（登入、註冊、信件連結頁）：置中的單欄卡片，頂端有正式環境色帶。 */
const route = useRoute();
watchEffect(() => {
  const page = typeof route.meta.title === "string" ? route.meta.title : "";
  document.title = `${page || "星軌 ERP-CRM"}｜正式環境`;
});
</script>

<template>
  <div class="auth-layout">
    <ProductionBand />
    <header class="auth-layout__head">
      <span class="auth-layout__brand">
        <svg class="auth-layout__logo" viewBox="0 0 32 32" aria-hidden="true">
          <ellipse cx="16" cy="16" rx="14" ry="6" transform="rotate(-24 16 16)" />
          <circle cx="16" cy="16" r="4.5" class="auth-layout__core" />
        </svg>
        星軌 <span class="num auth-layout__suffix">ERP-CRM</span>
      </span>
      <ProductionBadge />
    </header>
    <main id="main" class="auth-layout__main" tabindex="-1">
      <slot />
    </main>
  </div>
</template>

<style scoped>
.auth-layout {
  position: relative;
  min-height: 100dvh;
  display: grid;
  grid-template-rows: auto 1fr;
}
.auth-layout__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px var(--pad) 10px;
  border-bottom: 1px solid var(--line);
}
.auth-layout__brand {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-family: var(--font-display);
  font-weight: 700;
  letter-spacing: 0.12em;
}
.auth-layout__suffix {
  font-size: 0.7rem;
  color: var(--ink-faint);
}
.auth-layout__logo {
  width: 28px;
  height: 28px;
  fill: none;
  stroke: var(--accent);
  stroke-width: 1.5;
}
.auth-layout__core {
  fill: var(--accent);
  stroke: none;
}
.auth-layout__main {
  display: flex;
  justify-content: center;
  align-items: flex-start;
  padding: calc(var(--pad) * 2) 16px;
  outline: none;
}
</style>
