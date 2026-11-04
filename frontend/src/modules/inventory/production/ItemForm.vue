<script setup lang="ts">
import { computed, reactive, ref } from "vue";
import type { ItemOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import ItemPicker from "../../shared/production/ItemPicker.vue";
import { dollarsToMinor, isQty, minorToDollars } from "../../shared/production/qty";

/**
 * 商品表單：只放必要欄位，其餘收進「更多」。選「組合商品」才出現組成表；
 * 商品種類建立後不能改。編號不填由系統依流水號產生。
 */
const props = defineProps<{ item: ItemOut | null; prefill?: { code?: string; barcode?: string } }>();
const emit = defineEmits<{ saved: []; cancel: [] }>();

const store = useWorkspaceStore();
const API = "/api/v1/inventory/items";

const f = reactive({
  code: props.item?.code ?? props.prefill?.code ?? "",
  name: props.item?.name ?? "",
  stock_unit: props.item?.stock_unit ?? "",
  item_type: props.item?.item_type ?? "goods",
  tax_type: props.item?.tax_type ?? "taxable",
  replenish: props.item?.replenish ?? "",
  barcode: props.item?.barcode ?? props.prefill?.barcode ?? "",
  lot_tracked: props.item?.lot_tracked ?? false,
  allow_fraction: props.item?.allow_fraction ?? false,
  sale_price: props.item ? minorToDollars(props.item.sale_price_minor) : "",
});
const bundle = ref<{ key: number; id: string | null; text: string; qty: string }[]>(
  (props.item?.bundle_lines ?? []).map((l, i) => ({
    key: i,
    id: l.component_item_id,
    text: [l.code, l.name].filter(Boolean).join(" ") || l.component_item_id,
    qty: l.qty,
  })),
);
let nextKey = 100;
const error = ref("");
const stocked = computed(() => f.item_type !== "service" && f.item_type !== "bundle");

function addLine(): void {
  bundle.value.push({ key: nextKey++, id: null, text: "", qty: "1" });
}
if (f.item_type === "bundle" && bundle.value.length === 0) addLine();

function onType(): void {
  if (f.item_type === "bundle" && bundle.value.length === 0) addLine();
  if (!stocked.value) f.lot_tracked = false;
}

function body(): Record<string, unknown> | string {
  const b: Record<string, unknown> = {
    name: f.name.trim(),
    tax_type: f.tax_type,
    barcode: f.barcode.trim() || null,
    allow_fraction: f.allow_fraction,
    lot_tracked: stocked.value && f.lot_tracked,
  };
  if (!b.name) return "請填寫商品名稱。";
  if (f.code.trim()) b.code = f.code.trim();
  if (f.stock_unit.trim()) b.stock_unit = f.stock_unit.trim();
  if (!props.item) b.item_type = f.item_type;
  if (stocked.value && f.replenish) b.replenish = f.replenish;
  if (f.sale_price.trim()) {
    const m = dollarsToMinor(f.sale_price);
    if (m === null) return "售價請填數字，最多兩位小數。";
    b.sale_price_minor = m;
  }
  if (f.item_type === "bundle") {
    const lines = bundle.value.filter((l) => l.id || l.text);
    if (lines.length === 0 || lines.some((l) => !l.id)) return "組合商品要選好每一個組成商品。";
    if (lines.some((l) => !isQty(l.qty, true))) return "組成數量請填大於 0 的數字。";
    b.bundle_lines = lines.map((l) => ({ component_item_id: l.id, qty: l.qty }));
  }
  return b;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const b = body();
  if (typeof b === "string") {
    error.value = b;
    return;
  }
  const res = props.item
    ? await store.run("PATCH", `${API}/${encodeURIComponent(props.item.id)}`, b, { localError: true, recordVersion: props.item.row_version })
    : await store.run("POST", API, b, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  emit("saved");
}
</script>

<template>
  <form class="ppage__form" novalidate data-testid="item-form" @submit.prevent="submit">
    <label class="field">
      <span class="field__label">商品名稱 *</span>
      <input v-model="f.name" type="text" maxlength="200" data-testid="item-field-name" />
    </label>
    <label class="field">
      <span class="field__label">商品種類</span>
      <select v-model="f.item_type" :disabled="item !== null" data-testid="item-field-item_type" @change="onType">
        <option value="goods">一般商品</option>
        <option value="material">原料</option>
        <option value="semi">半成品</option>
        <option value="finished">成品</option>
        <option value="bundle">組合商品</option>
        <option value="service">服務或費用</option>
      </select>
      <span v-if="item" class="field__hint">商品種類建立後不能更改。</span>
    </label>
    <label class="field">
      <span class="field__label">單位</span>
      <input v-model="f.stock_unit" type="text" maxlength="20" placeholder="不填就是「個」" data-testid="item-field-stock_unit" />
    </label>
    <label class="field">
      <span class="field__label">售價（元）</span>
      <input v-model="f.sale_price" type="text" inputmode="decimal" data-testid="item-field-sale_price" />
    </label>
    <fieldset v-if="f.item_type === 'bundle'" class="ppage__section" data-testid="bundle-lines">
      <legend>組成商品</legend>
      <div v-for="(l, i) in bundle" :key="l.key" class="ppage__inline">
        <ItemPicker v-model="l.id" :text="l.text" label="組成商品" @select="(s) => (l.text = s?.text ?? l.text)" />
        <label class="field">
          <span class="field__label">數量</span>
          <input v-model="l.qty" type="text" inputmode="decimal" :data-testid="`bundle-qty-${i}`" />
        </label>
        <button type="button" class="btn btn--sm btn--ghost" @click="bundle.splice(i, 1)">移除</button>
      </div>
      <button type="button" class="btn btn--sm" @click="addLine">再加一個組成商品</button>
    </fieldset>
    <details class="field">
      <summary>更多</summary>
      <label class="field">
        <span class="field__label">商品編號</span>
        <input v-model="f.code" type="text" maxlength="40" placeholder="不填由系統產生" data-testid="item-field-code" />
      </label>
      <label class="field">
        <span class="field__label">條碼</span>
        <input v-model="f.barcode" type="text" maxlength="100" data-testid="item-field-barcode" />
      </label>
      <label class="field">
        <span class="field__label">稅別</span>
        <select v-model="f.tax_type" data-testid="item-field-tax_type">
          <option value="taxable">應稅</option>
          <option value="zero_rated">零稅率</option>
          <option value="exempt">免稅</option>
        </select>
      </label>
      <label v-if="stocked" class="field">
        <span class="field__label">補貨方式</span>
        <select v-model="f.replenish" data-testid="item-field-replenish">
          <option value="">（依商品種類預設）</option>
          <option value="buy">外購</option>
          <option value="make">自製</option>
          <option value="subcontract">委外加工</option>
        </select>
      </label>
      <label v-if="stocked" class="ppage__check"><input v-model="f.lot_tracked" type="checkbox" /> 要管理批號與效期</label>
      <label class="ppage__check"><input v-model="f.allow_fraction" type="checkbox" /> 數量可以有小數（例如公斤）</label>
    </details>
    <p v-if="error" class="ppage__error" role="alert" data-testid="item-error">{{ error }}</p>
    <div class="ppage__actions">
      <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="item-save">儲存</button>
      <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="emit('cancel')">取消</button>
    </div>
  </form>
</template>

<style scoped src="../../company/prod.css"></style>
