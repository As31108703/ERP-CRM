<script setup lang="ts">
import { computed } from "vue";

/**
 * 「錢的流向」一句話：後端依科目角色的句型組好 `effect` 與 `because`，這裡只負責排成
 * 「{effect} ← 因為 {because 以「、」連接}」，不改寫任何文字。
 */
const props = withDefaults(defineProps<{ flow: { effect: string; because: string[] }; testid?: string }>(), { testid: "money-flow" });

const reasons = computed(() => props.flow.because.filter((b) => typeof b === "string" && b.trim()).join("、"));
const sentence = computed(() => (reasons.value ? `${props.flow.effect} ← 因為${reasons.value}` : props.flow.effect));
</script>

<template>
  <p class="acc-flow" :data-testid="testid">{{ sentence }}</p>
</template>

<style scoped>
.acc-flow {
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
