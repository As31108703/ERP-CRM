<script setup lang="ts">
import { computed } from "vue";
import SharedPartyPicker from "../../../shared/production/PartyPicker.vue";

/**
 * 往來對象（客戶或供應商）選擇：會計單據的應收、應付、預收、預付等需要指定是誰。
 * 搜尋沿用進銷存的客戶／供應商選擇器；允許兩種時先選「客戶／供應商」再搜尋。
 */
type PartyKind = "customer" | "supplier";
const props = withDefaults(
  defineProps<{
    modelValue: string | null;
    kind?: PartyKind;
    kinds?: PartyKind[];
    savedLabel?: string | null;
    disabled?: boolean;
    testid?: string;
  }>(),
  { kind: "customer", kinds: () => ["customer", "supplier"], savedLabel: null, disabled: false, testid: "party" },
);
const emit = defineEmits<{
  "update:modelValue": [value: string | null];
  "update:kind": [kind: PartyKind];
  pick: [party: { id: string; name: string; kind: PartyKind } | null];
}>();

const KIND_TEXT: Record<PartyKind, string> = { customer: "客戶", supplier: "供應商" };
const current = computed<PartyKind>(() => (props.kinds.includes(props.kind) ? props.kind : props.kinds[0] ?? "customer"));

function switchKind(k: PartyKind): void {
  if (k === current.value) return;
  emit("update:kind", k);
  emit("update:modelValue", null);
  emit("pick", null);
}
function onPick(o: { value: string; label: string } | null): void {
  emit("pick", o ? { id: o.value, name: o.label, kind: current.value } : null);
}
</script>

<template>
  <div class="acc-party" :data-testid="testid">
    <div v-if="kinds.length > 1" class="acc-party__kinds" role="radiogroup" aria-label="往來對象種類">
      <label v-for="k in kinds" :key="k" class="acc-party__kind">
        <input type="radio" :checked="k === current" :disabled="disabled" :data-testid="`${testid}-kind-${k}`" @change="switchKind(k)" />
        {{ KIND_TEXT[k] }}
      </label>
    </div>
    <SharedPartyPicker
      :key="current"
      :kind="current"
      :model-value="modelValue ?? ''"
      :saved-label="savedLabel"
      :disabled="disabled"
      :testid="`${testid}-select`"
      @update:model-value="(v: string) => emit('update:modelValue', v || null)"
      @pick="onPick"
    />
  </div>
</template>

<style scoped>
.acc-party {
  display: grid;
  gap: 6px;
}
.acc-party__kinds {
  display: flex;
  gap: 12px;
}
.acc-party__kind {
  display: inline-flex;
  gap: 4px;
  align-items: center;
}
</style>
