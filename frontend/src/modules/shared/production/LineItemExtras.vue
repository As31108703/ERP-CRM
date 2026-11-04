<script setup lang="ts">
import { reactive, watch } from "vue";
import { get } from "../../../api/client";
import type { ItemOut } from "../../../api/types";
import { dollarsToMinor, fmtQty, minorToDollars } from "./qty";
import "./erp.css";

/**
 * 進貨與期初開帳明細的補充欄位：採購單位切換（箱／個，換算庫存數量與單價）、批號商品的有效期限。
 * 商品資料（單位、換算係數、批號管理、保存天數）先看明細自己帶的欄位，沒有再讀商品主檔。
 */
type Line = Record<string, unknown>;
interface Info { purchase_unit: string; stock_unit: string; purchase_factor: number; lot_tracked: boolean; shelf_life_days: number | null }

const props = defineProps<{
  lines: Line[];
  setLine: (i: number, change: Record<string, unknown>) => void;
  editable: boolean;
  units?: boolean;
  expiry?: boolean;
  baseDate?: string;
}>();

const cache = reactive<Record<string, Info | null>>({});
const asked = new Set<string>();

function fromRaw(l: Line): Partial<Info> {
  const raw = (l.raw as Line | undefined) ?? {};
  return {
    purchase_unit: raw.purchase_unit as string | undefined,
    stock_unit: raw.stock_unit as string | undefined,
    purchase_factor: raw.purchase_factor === undefined ? undefined : Number(raw.purchase_factor),
    lot_tracked: raw.lot_tracked as boolean | undefined,
    shelf_life_days: raw.shelf_life_days as number | null | undefined,
  };
}
function info(l: Line): Info | null {
  const r = fromRaw(l);
  const c = typeof l.item_id === "string" ? cache[l.item_id] : null;
  if (!c && r.purchase_factor === undefined) return null;
  return {
    purchase_unit: r.purchase_unit ?? c?.purchase_unit ?? "",
    stock_unit: r.stock_unit ?? c?.stock_unit ?? "",
    purchase_factor: r.purchase_factor ?? c?.purchase_factor ?? 1,
    lot_tracked: r.lot_tracked ?? c?.lot_tracked ?? false,
    shelf_life_days: r.shelf_life_days ?? c?.shelf_life_days ?? null,
  };
}

function addDays(base: string, days: number): string {
  const d = base ? new Date(`${base}T00:00:00`) : new Date();
  d.setDate(d.getDate() + days);
  const p = (n: number): string => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

async function ensure(): Promise<void> {
  for (let i = 0; i < props.lines.length; i++) {
    const l = props.lines[i];
    const id = l.item_id;
    if (typeof id !== "string" || asked.has(id)) continue;
    asked.add(id);
    try {
      const item = await get<ItemOut>(`/api/v1/inventory/items/${encodeURIComponent(id)}`);
      cache[id] = { purchase_unit: item.purchase_unit, stock_unit: item.stock_unit, purchase_factor: item.purchase_factor, lot_tracked: item.lot_tracked, shelf_life_days: item.shelf_life_days };
    } catch {
      cache[id] = null;
    }
  }
  if (!props.editable) return;
  props.lines.forEach((l, i) => {
    const inf = info(l);
    if (!inf) return;
    // 新列：有採購單位可換算時，預設以採購單位輸入
    if (props.units && inf.purchase_factor > 1 && l.unit === undefined) props.setLine(i, { unit: "purchase" });
    // 批號商品的有效期限：已知保存天數時帶入，仍可自己改
    if (props.expiry && inf.lot_tracked && inf.shelf_life_days && !l.expiry_date && !l.expiry_touched) props.setLine(i, { expiry_date: addDays(props.baseDate ?? "", inf.shelf_life_days) });
  });
}
watch(() => props.lines.map((l) => l.item_id).join(","), () => void ensure(), { immediate: true });

function stockQty(l: Line, inf: Info): string {
  const q = Number(l.qty);
  if (!Number.isFinite(q)) return "";
  const n = l.unit === "purchase" ? q * inf.purchase_factor : q;
  return fmtQty((Math.round(n * 10000) / 10000).toString());
}

/** 換單位時，單價（每個輸入單位）跟著換算：改成庫存單位 ÷ 係數，改成採購單位 × 係數。 */
function changeUnit(i: number, l: Line, inf: Info, next: string): void {
  const change: Record<string, unknown> = { unit: next };
  const prev = (l.unit as string | undefined) ?? "stock";
  const minor = typeof l.unit_price === "string" && l.unit_price !== "" ? dollarsToMinor(l.unit_price) : null;
  if (minor !== null && prev !== next) {
    const converted = next === "stock" ? Math.round(minor / inf.purchase_factor) : Math.round(minor * inf.purchase_factor);
    change.unit_price = minorToDollars(converted);
  }
  props.setLine(i, change);
}
</script>

<template>
  <ul class="ppage__list" data-testid="line-extras">
    <template v-for="(l, i) in lines" :key="String(l.key)">
      <li v-if="units && info(l) && info(l)!.purchase_factor > 1" class="ppage__row">
        <span class="ppage__name">{{ l.text }}</span>
        <select v-if="editable" :value="(l.unit as string) ?? 'stock'" :data-testid="`line-unit-${i}`" aria-label="進貨單位" @change="changeUnit(i, l, info(l)!, ($event.target as HTMLSelectElement).value)">
          <option value="purchase">{{ info(l)!.purchase_unit }}（採購單位）</option>
          <option value="stock">{{ info(l)!.stock_unit }}（庫存單位）</option>
        </select>
        <span class="ppage__meta" :data-testid="`unit-note-${i}`">入庫 {{ stockQty(l, info(l)!) }} {{ info(l)!.stock_unit }}</span>
      </li>
      <li v-if="expiry && info(l)?.lot_tracked" class="ppage__row">
        <span class="ppage__name">{{ l.text }}</span>
        <label class="field">
          <span class="field__label">有效期限</span>
          <input v-if="editable" :value="(l.expiry_date as string) ?? ''" type="date" :data-testid="`line-expiry-${i}`" @input="setLine(i, { expiry_date: ($event.target as HTMLInputElement).value, expiry_touched: true })" />
          <span v-else>{{ l.expiry_date ?? "未填" }}</span>
        </label>
      </li>
    </template>
  </ul>
</template>
