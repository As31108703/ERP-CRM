<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import type { PartyBalance } from "../../api/types";
import { useWorkspaceStore } from "../../stores/workspace";
import { yuan } from "../accounting/production/components/voucherApi";
import { fetchPartyBalance } from "../accounting/production/money/moneyApi";

/**
 * 客戶（或供應商）目前的欠款：「目前未收 23,000 元，其中逾期 5,000 元」。公司啟用會計且有 `arap:read`
 * 才讀取（`GET /api/v1/accounting/party-balance`）；沒有權限時不顯示、不呼叫。讀不到時不顯示（不影響其他資料）。
 */
const props = defineProps<{ partyKind: "customer" | "supplier"; partyId: string }>();

const store = useWorkspaceStore();
const allowed = computed(() => {
  const view = store.companyView;
  return !!view && view.modules.includes("accounting") && view.permissions.includes("arap:read");
});
const balance = shallowRef<PartyBalance | null>(null);
const failed = ref(false);
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  balance.value = null;
  failed.value = false;
  if (!allowed.value || !props.partyId) return;
  try {
    const b = await fetchPartyBalance(props.partyKind, props.partyId);
    if (mine === seq) balance.value = b;
  } catch {
    if (mine === seq) failed.value = true;
  }
}

const text = computed(() => {
  const b = balance.value;
  if (!b) return "";
  const parts: string[] = [];
  if (props.partyKind === "customer") {
    parts.push(b.receivable > 0 ? `目前未收 ${yuan(b.receivable)} 元${b.overdue > 0 ? `，其中逾期 ${yuan(b.overdue)} 元` : ""}` : "目前沒有未收的錢");
    if (b.advance > 0) parts.push(`預收 ${yuan(b.advance)} 元可以抵`);
  } else {
    parts.push(b.payable > 0 ? `目前未付 ${yuan(b.payable)} 元` : "目前沒有未付的錢");
    if (b.prepaid > 0) parts.push(`預付 ${yuan(b.prepaid)} 元可以抵`);
  }
  return parts.join("；");
});

watch([() => props.partyKind, () => props.partyId, allowed], () => void load(), { immediate: true });
</script>

<template>
  <p v-if="text" class="pbal" :class="{ 'pbal--overdue': partyKind === 'customer' && (balance?.overdue ?? 0) > 0 }" data-testid="party-balance">{{ text }}</p>
</template>

<style scoped>
.pbal {
  margin: 0;
  padding: 6px 10px;
  border-left: 3px solid var(--accent);
  background: color-mix(in srgb, var(--accent) 8%, transparent);
}
.pbal--overdue {
  border-left-color: var(--danger);
}
</style>
