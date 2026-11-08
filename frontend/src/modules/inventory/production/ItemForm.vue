<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { get } from "../../../api/client";
import type { ItemOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import ItemPicker from "../../shared/production/ItemPicker.vue";
import PartyPicker from "../../shared/production/PartyPicker.vue";
import { dollarsToMinor, isQty, minorToDollars } from "../../shared/production/qty";
import { useErpOptions } from "../../shared/production/useErpOptions";

/**
 * 商品表單：只放必要欄位，其餘收進「更多」。選「組合商品」才出現組成表；
 * 商品種類建立後不能改。編號不填由系統依流水號產生。商品種類的選項與名稱來自後端（沒有製造模組時
 * 不出現半成品、成品）。選填欄位清空後送 null（數量類送 0），後端才會清掉原本的值。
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
  wholesale_price: props.item ? minorToDollars(props.item.wholesale_price_minor) : "",
  spec: props.item?.spec ?? "",
  category: props.item?.category ?? "",
  shelf_life_days: props.item?.shelf_life_days != null ? String(props.item.shelf_life_days) : "",
  safety_stock: zeroBlank(props.item?.safety_stock),
  reorder_point: zeroBlank(props.item?.reorder_point),
  default_supplier_id: props.item?.default_supplier_id ?? "",
});
const supplierName = ref<string | null>(null);
const { options, loaded: optionsLoaded, failed: optionsFailed } = useErpOptions();
/** 商品種類選項：後端給的清單；修改既有商品時一定包含它目前的種類（以輸出的名稱顯示）。 */
const typeOptions = computed(() => {
  const list = [...options.value.item_types];
  const current = props.item?.item_type;
  if (current && !list.some((o) => o.value === current)) list.push({ value: current, label: props.item?.item_type_label || current });
  return list;
});

function zeroBlank(v: string | null | undefined): string {
  return v === null || v === undefined || Number(v) === 0 ? "" : String(v);
}

onMounted(async () => {
  const id = props.item?.default_supplier_id;
  if (!id) return;
  try {
    const res = await get<{ name?: string }>(`/api/v1/purchasing/suppliers/${encodeURIComponent(id)}`);
    supplierName.value = res.name ?? null;
  } catch {
    supplierName.value = null;
  }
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
/**
 * 有沒有庫存取自後端選項的 `stocked`。選項還沒讀到或讀取失敗時（`stockKnown` 為 false）不顯示庫存相關欄位，
 * 儲存時也不送這些欄位（不會把既有商品的批號管理等設定改掉，也不會替勞務商品送出安全存量）。
 * 讀到之後清單沒有這個種類時（例如停用製造模組後的半成品）當作有庫存。
 */
const stockKnown = computed(() => optionsLoaded.value && !optionsFailed.value);
const stocked = computed(() => stockKnown.value && options.value.item_types.find((o) => o.value === f.item_type)?.stocked !== false);

function addLine(): void {
  bundle.value.push({ key: nextKey++, id: null, text: "", qty: "1" });
}
if (f.item_type === "bundle" && bundle.value.length === 0) addLine();

function onType(): void {
  if (f.item_type === "bundle" && bundle.value.length === 0) addLine();
  if (stockKnown.value && !stocked.value) f.lot_tracked = false;
}

function body(): Record<string, unknown> | string {
  const b: Record<string, unknown> = {
    name: f.name.trim(),
    tax_type: f.tax_type,
    barcode: f.barcode.trim() || null,
    allow_fraction: f.allow_fraction,
  };
  if (stockKnown.value) b.lot_tracked = stocked.value && f.lot_tracked;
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
  b.spec = f.spec.trim() || null;
  b.category = f.category.trim() || null;
  if (f.wholesale_price.trim()) {
    const m = dollarsToMinor(f.wholesale_price);
    if (m === null) return "批發價請填數字，最多兩位小數。";
    b.wholesale_price_minor = m;
  } else b.wholesale_price_minor = null;
  if (stocked.value) {
    for (const [key, label] of [["safety_stock", "安全存量"], ["reorder_point", "再訂購點"]] as const) {
      const v = f[key].trim();
      if (v !== "" && !/^\d+(\.\d{1,4})?$/.test(v)) return `${label}請填 0 以上的數字（最多 4 位小數）。`;
      b[key] = v === "" ? "0" : v;
    }
    // 預設供應商只在新增或有改動時送出（清空送 null）：原本的供應商之後被封存時，改售價等其他欄位不會失敗
    const before = props.item?.default_supplier_id ?? "";
    if (props.item ? f.default_supplier_id !== before : f.default_supplier_id) b.default_supplier_id = f.default_supplier_id || null;
  }
  const days = f.shelf_life_days.trim();
  if (stocked.value && f.lot_tracked) {
    if (days !== "" && (!/^\d+$/.test(days) || Number(days) < 1 || Number(days) > 36500)) return "保存期限請填 1 到 36500 的整數天數。";
    b.shelf_life_days = days === "" ? null : Number(days);
  } else if (stockKnown.value && props.item?.shelf_life_days != null) b.shelf_life_days = null;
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
        <option v-for="o in typeOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
      </select>
      <span v-if="item" class="field__hint">商品種類建立後不能更改。</span>
      <span v-if="optionsFailed" class="field__hint" data-testid="item-options-failed">讀不到商品種類的設定，庫存相關欄位暫時不顯示，也不會變更；請重新整理後再試。</span>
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
          <option v-for="t in options.tax_types" :key="t.value" :value="t.value">{{ t.label }}</option>
        </select>
      </label>
      <label v-if="stocked" class="field">
        <span class="field__label">補貨方式</span>
        <select v-model="f.replenish" data-testid="item-field-replenish">
          <option value="">（依商品種類預設）</option>
          <option v-for="k in options.replenish_kinds" :key="k.value" :value="k.value">{{ k.label }}</option>
        </select>
      </label>
      <label class="field">
        <span class="field__label">批發價（元）</span>
        <input v-model="f.wholesale_price" type="text" inputmode="decimal" placeholder="不填就沒有批發價" data-testid="item-field-wholesale_price" />
      </label>
      <label class="field">
        <span class="field__label">規格</span>
        <input v-model="f.spec" type="text" maxlength="200" data-testid="item-field-spec" />
      </label>
      <label class="field">
        <span class="field__label">分類</span>
        <input v-model="f.category" type="text" maxlength="200" data-testid="item-field-category" />
      </label>
      <label v-if="stocked" class="field">
        <span class="field__label">預設供應商</span>
        <PartyPicker v-model="f.default_supplier_id" kind="supplier" :saved-label="supplierName" empty-label="（不指定）" testid="item-field-default_supplier_id" />
        <span class="field__hint">補貨建議會先用這家供應商。</span>
      </label>
      <label v-if="stocked" class="field">
        <span class="field__label">安全存量</span>
        <input v-model="f.safety_stock" type="text" inputmode="decimal" placeholder="不填就是 0" data-testid="item-field-safety_stock" />
      </label>
      <label v-if="stocked" class="field">
        <span class="field__label">再訂購點</span>
        <input v-model="f.reorder_point" type="text" inputmode="decimal" placeholder="不填就是 0" data-testid="item-field-reorder_point" />
        <span class="field__hint">可賣量低於這個數字時，會出現在補貨建議。</span>
      </label>
      <label v-if="stocked" class="ppage__check"><input v-model="f.lot_tracked" type="checkbox" /> 要管理批號與效期</label>
      <label v-if="stocked && f.lot_tracked" class="field">
        <span class="field__label">保存期限（天）</span>
        <input v-model="f.shelf_life_days" type="text" inputmode="numeric" placeholder="不填就不自動算到期日" data-testid="item-field-shelf_life_days" />
      </label>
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
