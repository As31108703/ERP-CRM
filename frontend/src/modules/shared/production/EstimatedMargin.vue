<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { get } from "../../../api/client";
import type { DocOut } from "../../../api/types";
import { formatCents } from "../../../lib/twd";
import { usePermissions } from "../../company/production";

/**
 * 每列的暫估毛利（只有 cost:read 才會顯示，也不會去呼叫 estimates）。
 * 售價取列的 `net_minor`（扣掉列折扣後的未稅金額，分）；成本是估計的單位成本乘以庫存數量
 * （`stock_qty`，沒有單位換算時用 `qty`）。折讓列、沒有金額或沒有成本的列顯示「—」或「尚未有成本」，
 * 成本來源是最近進價時標「暫估」。
 */
const props = defineProps<{ doc: DocOut | null }>();
const { can } = usePermissions();

interface Estimate { unit_cost_minor: number | null; source: "last_close" | "purchase_price" | null }
type Line = Record<string, unknown>;

const estimates = ref<Record<string, Estimate>>({});
const lines = computed<Line[]>(() => props.doc?.lines ?? []);
const ids = computed(() => [...new Set(lines.value.filter((l) => l.line_kind !== "adjustment" && typeof l.item_id === "string" && l.item_id).map((l) => String(l.item_id)))]);

let seq = 0;
watch(
  ids,
  async (list) => {
    const mine = ++seq;
    if (!can("cost:read") || list.length === 0) {
      estimates.value = {};
      return;
    }
    try {
      const res = await get<{ estimates?: Record<string, Estimate> }>(`/api/v1/costing/estimates?item_ids=${list.map(encodeURIComponent).join(",")}`);
      if (mine === seq) estimates.value = res.estimates ?? {};
    } catch {
      if (mine === seq) estimates.value = {};
    }
  },
  { immediate: true },
);

const DASH = "—";
const rows = computed(() =>
  lines.value.map((l) => {
    const name = String(l.item_name ?? l.description ?? "商品");
    const net = l.net_minor;
    if (l.line_kind === "adjustment" || typeof net !== "number") return { name, text: DASH, estimated: false };
    const e = estimates.value[String(l.item_id)];
    const unit = e?.unit_cost_minor;
    if (typeof unit !== "number") return { name, text: "尚未有成本", estimated: false };
    const qty = Number(l.stock_qty ?? l.qty ?? 0);
    if (!Number.isFinite(qty)) return { name, text: DASH, estimated: false };
    return { name, text: formatCents(net - Math.round(unit * qty)), estimated: e.source === "purchase_price" };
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
