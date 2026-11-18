<script setup lang="ts">
import { onBeforeUnmount, ref } from "vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { type ConsumerValues, LOVE_CODE_RE, looksLikeBarcode, MOBILE_BARCODE_RE, MSG_LOVE_FORMAT, MSG_MOBILE_FORMAT, verifyCode } from "./api";

/**
 * 消費者選項（預設收合）：載具（類別的選項與名稱來自後端 `einvoice_carrier_types`）、捐贈碼，
 * 以及要紙本時的名稱與地址。手機條碼（以「/」開頭）與捐贈碼在輸入時就檢查格式；格式不對直接說明、
 * 不問加值中心，格式對了停止輸入一下（`VERIFY_DELAY_MS`）才呼叫 verify，避免每打一個字問一次；
 * 加值中心的回答（訊息）照登，比較慢回來的舊回答不會蓋掉新的。`paper` 為 false 時不提供紙本
 * （註銷重開與修正不接受這個欄位）。
 */
const props = withDefaults(defineProps<{ paper?: boolean; testid?: string }>(), { paper: true, testid: "consumer" });
const model = defineModel<ConsumerValues>({ required: true });
const { options } = useErpOptions();

/** 停止輸入多久才問加值中心（毫秒）。 */
const VERIFY_DELAY_MS = 400;

type Check = { text: string; ok: boolean | null };
const barcodeCheck = ref<Check | null>(null);
const loveCheck = ref<Check | null>(null);
let barcodeSeq = 0;
let loveSeq = 0;
const timers: Record<"barcode" | "love", ReturnType<typeof setTimeout> | null> = { barcode: null, love: null };

function later(which: "barcode" | "love", run: () => void): void {
  if (timers[which]) clearTimeout(timers[which]!);
  timers[which] = setTimeout(() => {
    timers[which] = null;
    run();
  }, VERIFY_DELAY_MS);
}
onBeforeUnmount(() => {
  for (const t of Object.values(timers)) if (t) clearTimeout(t);
});

async function check(kind: "mobile_barcode" | "love_code", code: string, mine: () => boolean, set: (c: Check) => void): Promise<void> {
  try {
    const res = await verifyCode(kind, code);
    if (!mine()) return;
    set({ text: res.valid ? (kind === "mobile_barcode" ? "加值中心確認有這個手機條碼。" : "加值中心確認有這個捐贈碼。") : (res.message ?? ""), ok: res.valid });
  } catch (err) {
    if (mine()) set({ text: erpErrorMessage(err), ok: null });
  }
}

function onCarrierType(event: Event): void {
  const value = (event.target as HTMLSelectElement).value;
  model.value = { ...model.value, carrier_type: value, carrier_id: value ? model.value.carrier_id : "" };
  if (!value) {
    ++barcodeSeq;
    barcodeCheck.value = null;
  }
}

function onCarrier(event: Event): void {
  const value = (event.target as HTMLInputElement).value.toUpperCase();
  model.value = { ...model.value, carrier_id: value };
  const code = value.trim();
  const mine = ++barcodeSeq;
  if (!code || !looksLikeBarcode(code)) {
    barcodeCheck.value = null;
    return;
  }
  if (!MOBILE_BARCODE_RE.test(code)) {
    barcodeCheck.value = { text: MSG_MOBILE_FORMAT, ok: false };
    return;
  }
  barcodeCheck.value = { text: "正在向加值中心確認…", ok: null };
  later("barcode", () => void check("mobile_barcode", code, () => mine === barcodeSeq, (c) => (barcodeCheck.value = c)));
}

function onLove(event: Event): void {
  const value = (event.target as HTMLInputElement).value;
  model.value = { ...model.value, npoban: value };
  const code = value.trim();
  const mine = ++loveSeq;
  if (!code) {
    loveCheck.value = null;
    return;
  }
  if (!LOVE_CODE_RE.test(code)) {
    loveCheck.value = { text: MSG_LOVE_FORMAT, ok: false };
    return;
  }
  loveCheck.value = { text: "正在向加值中心確認…", ok: null };
  later("love", () => void check("love_code", code, () => mine === loveSeq, (c) => (loveCheck.value = c)));
}

function setField(key: "want_paper" | "buyer_name" | "buyer_address", value: string | boolean): void {
  model.value = { ...model.value, [key]: value };
}
</script>

<template>
  <details class="einv-consumer" :data-testid="props.testid">
    <summary>消費者選項（載具、捐贈<template v-if="props.paper">、紙本</template>）</summary>
    <p class="ppage__meta">都不填時，有 Email 就存到加值中心的會員載具。載具與捐贈碼只能擇一。</p>
    <label class="field">
      <span class="field__label">載具</span>
      <select :value="model.carrier_type" :data-testid="`${props.testid}-carrier-type`" @change="onCarrierType">
        <option value="">（不用載具）</option>
        <option v-for="t in options.einvoice_carrier_types" :key="t.value" :value="t.value">{{ t.label }}</option>
      </select>
    </label>
    <template v-if="model.carrier_type">
      <label class="field">
        <span class="field__label">載具號碼</span>
        <input :value="model.carrier_id" type="text" maxlength="64" autocomplete="off" spellcheck="false" placeholder="/ABC1234" :data-testid="`${props.testid}-barcode`" @input="onCarrier" />
      </label>
      <p v-if="barcodeCheck" class="einv-check" :class="{ 'einv-check--bad': barcodeCheck.ok === false }" role="status" :data-testid="`${props.testid}-barcode-check`">{{ barcodeCheck.text }}</p>
    </template>
    <label class="field">
      <span class="field__label">捐贈碼（愛心碼）</span>
      <input :value="model.npoban" type="text" inputmode="numeric" maxlength="7" autocomplete="off" :data-testid="`${props.testid}-love`" @input="onLove" />
    </label>
    <p v-if="loveCheck" class="einv-check" :class="{ 'einv-check--bad': loveCheck.ok === false }" role="status" :data-testid="`${props.testid}-love-check`">{{ loveCheck.text }}</p>
    <template v-if="props.paper">
      <label class="ppage__check">
        <input type="checkbox" :checked="model.want_paper" :data-testid="`${props.testid}-paper`" @change="setField('want_paper', ($event.target as HTMLInputElement).checked)" />
        買方要紙本發票
      </label>
      <template v-if="model.want_paper">
        <label class="field">
          <span class="field__label">買方姓名</span>
          <input :value="model.buyer_name" type="text" maxlength="200" :data-testid="`${props.testid}-name`" @input="setField('buyer_name', ($event.target as HTMLInputElement).value)" />
        </label>
        <label class="field">
          <span class="field__label">寄送地址</span>
          <input :value="model.buyer_address" type="text" maxlength="200" :data-testid="`${props.testid}-address`" @input="setField('buyer_address', ($event.target as HTMLInputElement).value)" />
        </label>
      </template>
    </template>
  </details>
</template>

<style scoped>
.einv-consumer {
  display: grid;
  gap: 8px;
  padding: 8px 12px;
  border: 1px dashed var(--line);
  border-radius: var(--radius-sm);
}
.einv-consumer[open] {
  padding-bottom: 12px;
}
.einv-consumer summary {
  cursor: pointer;
  font-weight: 600;
}
.einv-consumer .field,
.einv-consumer .ppage__check {
  margin-top: 8px;
}
.einv-check {
  margin: 4px 0 0;
  font-size: 0.85rem;
  color: var(--ink-dim);
}
.einv-check--bad {
  color: var(--danger);
}
.ppage__meta {
  margin: 8px 0 0;
  font-size: 0.82rem;
  color: var(--ink-dim);
}
.ppage__check {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 32px;
}
.ppage__check input {
  width: 16px;
  height: 16px;
  min-height: auto;
}
</style>
