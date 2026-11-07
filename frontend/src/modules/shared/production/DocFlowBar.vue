<script setup lang="ts">
import { RouterLink } from "vue-router";
import type { FlowStep } from "../../../api/types";
import { docPath } from "./routes";
import "./erp.css";

/** 單據流程列：有單據頁的每一段都可以點；進行中的段落顯示進度（例如「已收 3／5」）。 */
defineProps<{ flow: FlowStep[] }>();

const STATE: Record<string, string> = { done: "✓", partial: "進行中", pending: "尚未開始" };
</script>

<template>
  <ol v-if="flow.length" class="erp-flow" aria-label="單據流程">
    <li v-for="(s, i) in flow" :key="`${s.kind}-${s.id ?? i}`" class="erp-flow__step" :class="`erp-flow__step--${s.state}`">
      <RouterLink v-if="s.id && docPath(s.kind, s.id)" :to="docPath(s.kind, s.id)!">{{ s.label }}<template v-if="s.doc_no"> {{ s.doc_no }}</template></RouterLink>
      <span v-else>{{ s.label }}<template v-if="s.doc_no"> {{ s.doc_no }}</template></span>
      {{ " " }}<span class="erp-flow__state" :title="s.state === 'done' ? '已完成' : undefined"> {{ s.progress ?? STATE[s.state] }}</span>
    </li>
  </ol>
</template>
