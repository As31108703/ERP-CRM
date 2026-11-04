<script setup lang="ts">
import { reactive, ref } from "vue";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import ItemPicker from "../../shared/production/ItemPicker.vue";
import { dollarsToMinor, fmtQty, minorToDollars } from "../../shared/production/qty";
import { useMasterList } from "../../shared/production/useMasterList";

/** 價格規則：特價（固定單價）與數量折扣（買滿幾件打折）。訂單開立時自動套用；門市銷售以收銀機的金額為準，不套用。 */
interface Rule {
  id: string; kind: "special_price" | "qty_discount"; label: string; item_id: string | null; item_name?: string | null; category: string | null;
  price_minor: number | null; price_includes_tax: boolean | null; min_qty: string | null; discount_pct: string | number | null;
  starts_on: string | null; ends_on: string | null; archived_at: string | null; row_version: number;
}
const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/retail/price-rules";
const list = useMasterList<Rule>(API);
const { items, loading, loadError, error: listError, showArchived } = list;
const editing = ref<Rule | null>(null);
const creating = ref(false);
const error = ref("");
const itemId = ref<string | null>(null);
const itemText = ref("");
const v = reactive({ kind: "special_price" as Rule["kind"], label: "", scope: "item" as "item" | "category", category: "", price: "", includesTax: true, minQty: "", discountPct: "", startsOn: "", endsOn: "" });

function open(row: Rule | null): void {
  editing.value = row;
  creating.value = row === null;
  error.value = "";
  v.kind = row?.kind ?? "special_price";
  v.label = row?.label ?? "";
  v.scope = row && !row.item_id && row.category ? "category" : "item";
  v.category = row?.category ?? "";
  v.price = minorToDollars(row?.price_minor);
  v.includesTax = row?.price_includes_tax ?? true;
  v.minQty = row?.min_qty ? fmtQty(row.min_qty) : "";
  v.discountPct = row?.discount_pct !== null && row?.discount_pct !== undefined ? String(row.discount_pct) : "";
  v.startsOn = row?.starts_on ?? "";
  v.endsOn = row?.ends_on ?? "";
  itemId.value = row?.item_id ?? null;
  itemText.value = row?.item_name ?? "";
}
function close(): void {
  editing.value = null;
  creating.value = false;
}

function body(): Record<string, unknown> | string {
  const label = v.label.trim();
  if (!label) return "請替這條規則取個名字，例如「週年慶特價」。";
  const b: Record<string, unknown> = { kind: v.kind, label, starts_on: v.startsOn || null, ends_on: v.endsOn || null };
  if (v.startsOn && v.endsOn && v.endsOn < v.startsOn) return "結束日不能早於開始日。";
  const byCategory = v.kind === "qty_discount" && v.scope === "category";
  if (byCategory) {
    if (!v.category.trim()) return "請填商品分類。";
    b.category = v.category.trim();
  } else {
    if (!itemId.value) return "請選擇要套用的商品。";
    b.item_id = itemId.value;
  }
  if (v.kind === "special_price") {
    const m = dollarsToMinor(v.price);
    if (m === null) return "特價請填數字，最多兩位小數。";
    b.price_minor = m;
    b.price_includes_tax = v.includesTax;
  } else {
    if (!/^\d+(\.\d{1,4})?$/.test(v.minQty.trim()) || Number(v.minQty) <= 0) return "「買滿幾件」請填大於 0 的數字。";
    const pct = Number(v.discountPct);
    if (!/^\d+(\.\d{1,2})?$/.test(v.discountPct.trim()) || !(pct > 0 && pct < 100)) return "折扣請填 0 到 100 之間的百分比，例如 10 代表減 10%（打 9 折）。";
    b.min_qty = v.minQty.trim();
    b.discount_pct = v.discountPct.trim();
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
  const row = editing.value;
  const res = row ? await store.run("PATCH", `${API}/${encodeURIComponent(row.id)}`, b, { localError: true, recordVersion: row.row_version }) : await store.run("POST", API, b, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  close();
  await list.load();
}

function summary(r: Rule): string {
  const scope = r.item_name ?? r.category ?? "";
  const when = r.starts_on || r.ends_on ? `${r.starts_on ?? "不限"} ～ ${r.ends_on ?? "不限"}` : "不限期間";
  const what = r.kind === "special_price" ? `特價 ${minorToDollars(r.price_minor)} 元${r.price_includes_tax ? "（含稅）" : "（未稅）"}` : `買滿 ${fmtQty(r.min_qty ?? "")} 件減 ${r.discount_pct}%`;
  return `${scope ? `${scope} · ` : ""}${what} · ${when}`;
}
</script>

<template>
  <div class="ppage" data-testid="page-price-rules">
    <PageHead code="PRC" title="價格規則" lead="設定特價或買越多越便宜。開訂單時符合的規則會自動套用；兩種同時符合時用特價。">
      <button v-if="can('retail:write')" type="button" class="btn btn--primary" data-testid="rule-create" @click="open(null)">新增價格規則</button>
    </PageHead>
    <label class="ppage__check"><input v-model="showArchived" type="checkbox" /> 顯示已停用</label>
    <section v-if="creating || editing" class="ppage__section">
      <h2 class="ppage__section-title">{{ editing ? "修改價格規則" : "新增價格規則" }}</h2>
      <form class="ppage__form" novalidate data-testid="rule-form" @submit.prevent="submit">
        <label class="field">
          <span class="field__label">規則種類</span>
          <select v-model="v.kind" :disabled="editing !== null" data-testid="rule-kind">
            <option value="special_price">特價（固定單價）</option>
            <option value="qty_discount">數量折扣（買滿幾件打折）</option>
          </select>
        </label>
        <label class="field"><span class="field__label">規則名稱 *</span><input v-model="v.label" type="text" maxlength="100" data-testid="rule-label" /></label>
        <label v-if="v.kind === 'qty_discount'" class="field">
          <span class="field__label">套用範圍</span>
          <select v-model="v.scope" data-testid="rule-scope">
            <option value="item">單一商品</option>
            <option value="category">整個商品分類</option>
          </select>
        </label>
        <label v-if="v.kind === 'special_price' || v.scope === 'item'" class="field"><span class="field__label">商品 *</span><ItemPicker v-model="itemId" :text="itemText" /></label>
        <label v-else class="field"><span class="field__label">商品分類 *</span><input v-model="v.category" type="text" maxlength="100" data-testid="rule-category" /></label>
        <template v-if="v.kind === 'special_price'">
          <label class="field"><span class="field__label">特價（元）*</span><input v-model="v.price" type="text" inputmode="decimal" data-testid="rule-price" /></label>
          <label class="ppage__check"><input v-model="v.includesTax" type="checkbox" data-testid="rule-includes-tax" /> 這個特價已經含稅</label>
        </template>
        <template v-else>
          <label class="field"><span class="field__label">買滿幾件 *</span><input v-model="v.minQty" type="text" inputmode="decimal" data-testid="rule-min-qty" /></label>
          <label class="field"><span class="field__label">折扣（%）*</span><input v-model="v.discountPct" type="text" inputmode="decimal" data-testid="rule-discount-pct" /><span class="field__hint">填 10 代表減 10%，也就是打 9 折。</span></label>
        </template>
        <label class="field"><span class="field__label">開始日</span><input v-model="v.startsOn" type="date" data-testid="rule-starts" /></label>
        <label class="field"><span class="field__label">結束日</span><input v-model="v.endsOn" type="date" data-testid="rule-ends" /></label>
        <p v-if="error" class="ppage__error" role="alert" data-testid="rule-error">{{ error }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="rule-save">儲存</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="close">取消</button>
        </div>
      </form>
    </section>
    <section class="ppage__section">
      <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
      <p v-if="listError" class="ppage__error" role="alert">{{ listError }}</p>
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">還沒有價格規則。</p>
      <ul class="ppage__list">
        <li v-for="r in items" :key="r.id" class="ppage__row" data-testid="rule-row">
          <div class="ppage__main">
            <span class="ppage__name">{{ r.label }} <span v-if="r.archived_at" class="badge badge--muted">已停用</span></span>
            <span class="ppage__meta">{{ summary(r) }}</span>
          </div>
          <div v-if="can('retail:write') && !r.archived_at" class="ppage__actions">
            <button type="button" class="btn btn--sm" @click="open(r)">修改</button>
            <button type="button" class="btn btn--sm btn--ghost" @click="list.setArchived(r, true)">停用</button>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
