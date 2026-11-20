<script setup lang="ts">
import { computed, ref } from "vue";
import { RouterLink, RouterView, useRoute, useRouter } from "vue-router";
import ReauthDialog from "./pages/ReauthDialog.vue";
import { can, logout, operator } from "./platformApi";
import { NAV } from "./router";

/**
 * 平台管理後台的版面：頂端的平台色帶（與正式環境的紅黃斜紋、支援模式的色帶都不同）、標題「星軌平台管理」、
 * 目前的營運人員與登出、依能力顯示的導覽列。重新驗證對話框掛在這裡，任何頁面的敏感操作都可以叫出來。
 */
const route = useRoute();
const router = useRouter();
const nav = computed(() => (operator.value ? NAV.filter((n) => can(n.capability)) : []));
const showNav = computed(() => route.meta.public !== true && operator.value !== null);
const leaving = ref(false);

async function signOut(): Promise<void> {
  if (leaving.value) return;
  leaving.value = true;
  try {
    await logout();
  } catch {
    // 工作階段已經失效也一樣回到登入頁
  } finally {
    leaving.value = false;
  }
  await router.replace({ name: "login" });
}
</script>

<template>
  <div class="pf-app" data-testid="platform-app">
    <div class="pf-band" data-testid="platform-band" aria-hidden="true" />
    <a class="pf-skip" href="#pf-main">跳到主要內容</a>
    <header class="pf-head">
      <span class="pf-brand">
        <svg class="pf-brand__logo" viewBox="0 0 32 32" aria-hidden="true">
          <ellipse cx="16" cy="16" rx="14" ry="6" transform="rotate(-24 16 16)" />
          <circle cx="16" cy="16" r="4.5" class="pf-brand__core" />
        </svg>
        <span data-testid="platform-title">星軌平台管理</span>
      </span>
      <div v-if="showNav && operator" class="pf-who">
        <span class="pf-who__name" data-testid="platform-operator">{{ operator.display_name }}・{{ operator.role_label }}</span>
        <button type="button" class="btn btn--sm btn--ghost" :disabled="leaving" data-testid="platform-logout" @click="signOut">登出</button>
      </div>
    </header>
    <nav v-if="showNav" class="pf-nav" aria-label="平台管理">
      <RouterLink v-for="n in nav" :key="n.name" :to="{ name: n.name }" class="pf-nav__link" :data-testid="`platform-nav-${n.name}`">
        {{ n.label }}
      </RouterLink>
    </nav>
    <main id="pf-main" class="pf-main" tabindex="-1">
      <RouterView />
    </main>
    <ReauthDialog />
  </div>
</template>
