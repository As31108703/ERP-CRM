<script setup lang="ts">
import { RouterLink } from "vue-router";
import type { FlowStep } from "../../../api/types";
import { docPath } from "./routes";
import "./erp.css";

/** 單據流程列：每一段都可以點，連到那張單據。 */
defineProps<{ flow: FlowStep[] }>();
</script>

<template>
  <ol v-if="flow.length" class="erp-flow" aria-label="單據流程">
    <li v-for="(s, i) in flow" :key="`${s.kind}-${s.id ?? i}`" class="erp-flow__step" :class="{ 'erp-flow__step--current': s.current }">
      <RouterLink v-if="s.id" :to="docPath(s.kind, s.id)" :aria-current="s.current ? 'step' : undefined">{{ s.label }}<template v-if="s.doc_no"> {{ s.doc_no }}</template></RouterLink>
      <span v-else>{{ s.label }}</span>
    </li>
  </ol>
</template>
