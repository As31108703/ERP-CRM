<script setup lang="ts">
import { shallowRef } from "vue";
import { RouterLink } from "vue-router";
import type { AccAction } from "../../../../api/types";
import PageHead from "../../../shared/PageHead.vue";
import DocList from "../../../shared/production/DocList.vue";

/**
 * 收款、付款、費用的清單。「新增」按鈕只照清單輸出的 `create_actions`（後端依權限給，文字也是後端的）；
 * 沒有 `to` 時前往 `newPath`。
 */
defineProps<{ base: string; kind: string; code: string; title: string; lead: string; newPath: string; testid: string; links?: { to: string; label: string }[] }>();

const createActions = shallowRef<AccAction[]>([]);
function onLoaded(page: { create_actions?: AccAction[] }): void {
  createActions.value = (page.create_actions ?? []).filter((a) => a.verb === "create");
}
</script>

<template>
  <div class="ppage" :data-testid="`page-${testid}s`">
    <PageHead :code="code" :title="title" :lead="lead">
      <RouterLink v-for="l in links ?? []" :key="l.to" :to="l.to" class="btn">{{ l.label }}</RouterLink>
      <RouterLink v-for="a in createActions" :key="a.verb" :to="a.to || newPath" class="btn btn--primary" :data-testid="`${testid}-create`">{{ a.label }}</RouterLink>
    </PageHead>
    <section class="ppage__section">
      <DocList :base="base" :kind="kind" @loaded="onLoaded" />
    </section>
  </div>
</template>

<style scoped src="../../../company/prod.css"></style>
