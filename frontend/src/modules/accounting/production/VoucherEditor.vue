<script setup lang="ts">
import { computed, ref } from "vue";
import type { AccountOut } from "../../../api/types";
import AccountPicker from "./components/AccountPicker.vue";
import PartyPicker from "./components/PartyPicker.vue";
import { blankLine, type EditLine, parseAmount, yuan } from "./components/voucherApi";

/**
 * 借貸分錄編輯（給記帳士與會計）：每列選科目、填借方或貸方金額；需要往來對象的科目再選客戶或供應商。
 * `lockAmounts`：自動傳票調整時只能改科目與往來對象，金額與列數不能動。
 */
withDefaults(defineProps<{ lockAmounts?: boolean; disabled?: boolean; testid?: string }>(), {
  lockAmounts: false,
  disabled: false,
  testid: "lines",
});
const lines = defineModel<EditLine[]>({ required: true });

/** 同一時間只開一個科目選擇器，放在那一列底下。 */
const picking = ref<number | null>(null);

function toggle(i: number): void {
  picking.value = picking.value === i ? null : i;
}

function pick(i: number, a: AccountOut | null): void {
  const l = lines.value[i];
  if (!l || !a) return;
  l.account_id = a.id;
  l.account_text = `${a.code} ${a.name}`;
  if (l.requires_party !== a.requires_party) {
    l.requires_party = a.requires_party;
    l.party_id = null;
    l.party_name = null;
  }
  picking.value = null;
}

function add(): void {
  lines.value.push(blankLine());
}
function remove(i: number): void {
  lines.value.splice(i, 1);
  picking.value = null;
}

const totals = computed(() => {
  let debit = 0;
  let credit = 0;
  for (const l of lines.value) {
    debit += parseAmount(l.debit) ?? 0;
    credit += parseAmount(l.credit) ?? 0;
  }
  return { debit, credit, diff: Math.abs(debit - credit) };
});
const partyKinds = (k: string) => k === "customer" || k === "supplier";
</script>

<template>
  <div class="acc-ve" :data-testid="testid">
    <ol class="acc-ve__list">
      <li v-for="(l, i) in lines" :key="l.key" class="acc-ve__row" :data-testid="`${testid}-row-${i}`">
        <div class="acc-ve__account">
          <span class="acc-ve__no num" aria-hidden="true">{{ i + 1 }}</span>
          <span class="acc-ve__acc-text">{{ l.account_text || "（還沒選科目）" }}</span>
          <button type="button" class="btn btn--sm" :disabled="disabled" :data-testid="`${testid}-pick-${i}`" @click="toggle(i)">
            {{ l.account_id ? "換科目" : "選科目" }}
          </button>
        </div>
        <AccountPicker
          v-if="picking === i"
          :model-value="l.account_id"
          :testid="`${testid}-picker`"
          @pick="pick(i, $event)"
        />
        <template v-if="l.requires_party">
          <PartyPicker
            v-if="partyKinds(l.party_kind)"
            v-model="l.party_id"
            :kind="l.party_kind as 'customer' | 'supplier'"
            :saved-label="l.party_name"
            :disabled="disabled"
            :testid="`${testid}-party-${i}`"
            @update:kind="l.party_kind = $event"
            @pick="l.party_name = $event?.name ?? null"
          />
          <span v-else class="acc-ve__party">往來對象：{{ l.party_name }}</span>
        </template>
        <div class="acc-ve__amounts">
          <label class="field">
            <span class="field__label">借方</span>
            <input v-model="l.debit" type="text" inputmode="numeric" class="num" :disabled="disabled || lockAmounts" :data-testid="`${testid}-debit-${i}`" />
          </label>
          <label class="field">
            <span class="field__label">貸方</span>
            <input v-model="l.credit" type="text" inputmode="numeric" class="num" :disabled="disabled || lockAmounts" :data-testid="`${testid}-credit-${i}`" />
          </label>
          <label class="field acc-ve__memo">
            <span class="field__label">備註</span>
            <input v-model="l.memo" type="text" maxlength="200" :disabled="disabled" :data-testid="`${testid}-memo-${i}`" />
          </label>
          <button
            v-if="!lockAmounts && lines.length > 2"
            type="button"
            class="btn btn--sm btn--ghost"
            :disabled="disabled"
            :data-testid="`${testid}-remove-${i}`"
            @click="remove(i)"
          >
            刪除這列
          </button>
        </div>
      </li>
    </ol>
    <div class="acc-ve__foot">
      <button v-if="!lockAmounts" type="button" class="btn btn--sm" :disabled="disabled" :data-testid="`${testid}-add`" @click="add">加一列</button>
      <span class="acc-ve__totals num" :data-testid="`${testid}-totals`">
        借方合計 {{ yuan(totals.debit) }}、貸方合計 {{ yuan(totals.credit) }}<template v-if="totals.diff">，差 {{ yuan(totals.diff) }} 元</template>
      </span>
    </div>
  </div>
</template>

<style scoped>
.acc-ve {
  display: grid;
  gap: 8px;
}
.acc-ve__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 8px;
}
.acc-ve__row {
  display: grid;
  gap: 6px;
  padding: 8px 10px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.acc-ve__account {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
}
.acc-ve__no {
  color: var(--ink-faint);
}
.acc-ve__acc-text {
  flex: 1 1 160px;
  overflow-wrap: anywhere;
}
.acc-ve__amounts {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 8px;
}
.acc-ve__amounts .field {
  flex: 1 1 120px;
  min-width: 0;
}
.acc-ve__memo {
  flex: 2 1 200px;
}
.acc-ve__party {
  font-size: 0.9rem;
  color: var(--ink-dim);
}
.acc-ve__foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.acc-ve__totals {
  font-size: 0.9rem;
  color: var(--ink-dim);
}
</style>
