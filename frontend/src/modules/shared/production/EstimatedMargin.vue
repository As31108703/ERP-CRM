<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { get } from "../../../api/client";
import type { DocOut } from "../../../api/types";
import { formatCents } from "../../../lib/twd";
import { usePermissions } from "../../company/production";

/**
 * 每列的暫估毛利（只有 cost:read 才會顯示，也不會去呼叫 estimates）。成本來源：
 * 上個已結算月份的平均成本（不標示），或最近進價（標「暫估」）；都沒有時顯示「尚未有成本」。
 * 售價以訂單／出貨單的列計算（扣掉列折扣；單價已含稅的訂單先扣 5% 營業稅）。
 */
const props = defineProps<{ doc: DocOut | null }>();
const { can } = usePermissions();

interface Estimate { unit_cost_minor: number | null; source: "last_close" | "purchase_price" | null }
type Line = Record<string, unknown>;

const estimates = ref<Record<string, Estimate>>({});
const lines = computed<Line[]>(() => (props.doc?.lines ?? []).filter((l) => typeof l.item_id === "string" && l.item_id));
const ids = computed(() => [...new Set(lines.value.map((l) => String(l.item_id)))]);

watch(
  ids,
  async (list) => {
    if (!can("cost:read") || list.length === 0) {
      estimates.value = {};
      return;
    }
    try {
      const res = await get<Record<string, unknown>>(`/api/v1/costing/estimates?item_ids=${list.map(encodeURIComponent).join(",")}`);
      const body = (res.estimates ?? res.items ?? res) as Record<string, Estimate>;
      estimates.value = body;
    } catch {
      estimates.value = {};
    }
  },
  { immediate: true },
);

function revenue(l: Line): number {
  const gross = Number(l.unit_price_minor ?? 0) * Number(l.qty ?? 0) * (1 - Number(l.discount_pct ?? 0) / 100);
  const taxed = props.doc?.price_includes_tax === true && (l.tax_type === undefined || l.tax_type === "taxable");
  return Math.round(taxed ? gross / 1.05 : gross);
}

const rows = computed(() =>
  lines.value.map((l) => {
    const e = estimates.value[String(l.item_id)];
    const unit = e?.unit_cost_minor;
    const name = String(l.item_name ?? l.description ?? "商品");
    if (unit === null || unit === undefined) return { name, text: "尚未有成本", estimated: false };
    return { name, text: formatCents(revenue(l) - Math.round(unit * Number(l.qty ?? 0))), estimated: e.source === "purchase_price" };
  }),
);
</script>

<template>
  <div v-if="can('cost:read') && rows.length" data-testid="est-margin">
    <h3>暫估毛利</h3>
    <ul class="ppage__list">
      <li v-for="(r, i) in rows" :key="i" class="ppage__row" :data-testid="`est-margin-${i}`">
        <span>{{ r.name }}</span>
        <span class="ppage__meta">{{ r.text }}<span v-if="r.estimated" class="badge" data-testid="est-badge">暫估</span></span>
      </li>
    </ul>
  </div>
</template>
