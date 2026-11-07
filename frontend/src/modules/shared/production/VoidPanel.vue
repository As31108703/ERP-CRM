<script setup lang="ts">
import type { DocVoid } from "../../../api/types";
import "./erp.css";

/** 不能作廢時說明原因，並提供替代做法（例如改開退回單）。 */
defineProps<{ void: DocVoid; busy?: boolean }>();
const emit = defineEmits<{ alternative: [kind: string] }>();
</script>

<template>
  <div v-if="!$props.void.allowed && $props.void.reason" class="erp-void" role="note" data-testid="void-panel">
    <p>{{ $props.void.reason }}</p>
    <button
      v-if="$props.void.alternative"
      type="button"
      class="btn"
      :disabled="busy"
      data-testid="void-alternative"
      @click="emit('alternative', $props.void.alternative!.kind ?? '')"
    >
      {{ $props.void.alternative.label }}
    </button>
  </div>
</template>
