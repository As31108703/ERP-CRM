<script setup lang="ts">
import { computed, defineAsyncComponent, type Component } from "vue";
import { useRoute } from "vue-router";
import { useAuthStore } from "../stores/auth";
import PlaceholderView from "./PlaceholderView.vue";

/** `/m/:module` 依模組載入對應頁面；未知模組顯示建置中。 */
const PAGES: Record<string, Component> = {
  crm: defineAsyncComponent(() => import("../modules/crm/CrmPage.vue")),
  inventory: defineAsyncComponent(() => import("../modules/inventory/InventoryPage.vue")),
  sales: defineAsyncComponent(() => import("../modules/sales/SalesPage.vue")),
  wallets: defineAsyncComponent(() => import("../modules/wallets/WalletsPage.vue")),
  services: defineAsyncComponent(() => import("../modules/services/ServicesPage.vue")),
  manufacturing: defineAsyncComponent(() => import("../modules/manufacturing/ManufacturingPage.vue")),
  projects: defineAsyncComponent(() => import("../modules/projects/ProjectsPage.vue")),
};

/** 正式模式的模組頁（以分頁讀取真實資料；模擬模式的頁面不變）。 */
const PRODUCTION_PAGES: Record<string, Component> = {
  crm: defineAsyncComponent(() => import("../modules/crm/CrmProductionPage.vue")),
};

const route = useRoute();
const auth = useAuthStore();
const module = computed(() => (typeof route.params.module === "string" ? route.params.module : ""));
const page = computed(() => (auth.isProduction ? PRODUCTION_PAGES[module.value] : PAGES[module.value]) ?? PlaceholderView);
</script>

<template>
  <component :is="page" :key="module" />
</template>
