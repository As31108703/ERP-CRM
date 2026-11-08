<script setup lang="ts">
import { ref } from "vue";
import { get } from "../../../api/client";
import type { DocOut, WoMaterialOut } from "../../../api/types";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { NOTES_FIELD } from "../../shared/production/docColumns";
import { fmtQty } from "../../shared/production/qty";
import ComponentLines from "./ComponentLines.vue";
import { type ComponentColumn, type ComponentRow, blankComponent, componentBody, resolveComponents, rowsKey } from "./componentLines";
import { WORK_ORDERS, WORK_ORDER_CREATES, itemLabel } from "./mfgApi";

/**
 * 工單：主件、數量、預計日期、領料倉與入庫倉，可勾選委外加工（出現供應商與加工單價）。
 * 用料表在草稿可以修改（含「倒扣料」），下達後唯讀並顯示應領、已領、已退（委外另有已發料到協力廠）。
 * 主要按鈕取自後端的 `next_action`；沒有時以第一個 `create_actions`（例如「完工入庫」）為主要按鈕。
 */
const COLUMNS: ComponentColumn[] = [
  { key: "line_qty", label: "用量", kind: "qty" },
  { key: "base_qty", label: "基準數量", kind: "qty" },
  { key: "scrap_pct", label: "損耗率（%）", kind: "pct" },
  { key: "notes", label: "備註", kind: "text" },
];
const DEFAULTS = { base_qty: "1" };

const isSubcontract = (form: Record<string, unknown>): boolean => form.subcontract === true;

/**
 * 選了主件後，「委外加工」依主件的補貨方式預填（後端沒收到這個欄位時也是依補貨方式決定，
 * 預填讓畫面和儲存結果一致）；使用者之後仍可以改。讀不到商品時維持原狀，交給後端決定。
 */
let pickSeq = 0;
async function prefillFromItem(id: string | null, set: (key: string, value: unknown) => void): Promise<void> {
  const mine = ++pickSeq;
  if (!id) return;
  try {
    const item = await get<{ replenish?: string | null }>(`/api/v1/inventory/items/${encodeURIComponent(id)}`);
    if (mine === pickSeq) set("subcontract", item.replenish === "subcontract");
  } catch {
    /* 讀不到商品：不預填 */
  }
}

const materials = ref<ComponentRow[]>([blankComponent(COLUMNS, DEFAULTS)]);
const materialsSnap = ref("");

function toRows(list: WoMaterialOut[]): ComponentRow[] {
  const rows = list.map((m) => {
    const row = blankComponent(COLUMNS, DEFAULTS);
    row.item_id = m.item_id;
    row.text = itemLabel(m.item_code, m.item_name);
    row.values = { line_qty: fmtQty(String(m.line_qty ?? "")), base_qty: fmtQty(String(m.base_qty ?? "")), scrap_pct: fmtQty(String(m.scrap_pct ?? "")), notes: m.notes ?? "" };
    row.backflush = m.backflush === true;
    return row;
  });
  return rows.length ? rows : [blankComponent(COLUMNS, DEFAULTS)];
}

function materialList(doc: DocOut | null): WoMaterialOut[] {
  return Array.isArray(doc?.materials) ? (doc!.materials as WoMaterialOut[]) : [];
}

const cfg: DocConfig = {
  base: WORK_ORDERS,
  kind: "mfg_work_order",
  title: "工單",
  path: "/erp/manufacturing/work-orders",
  writePermission: "manufacturing:write",
  headerFields: [
    { key: "item_id", label: "主件", type: "item", required: true, createOnly: true, savedText: (d) => itemLabel(d.item_code, d.item_name), onPick: prefillFromItem },
    { key: "planned_qty", label: "數量", type: "qty", required: true },
    { key: "planned_start", label: "預計開工日", type: "date" },
    { key: "planned_end", label: "預計完工日", type: "date" },
    { key: "issue_warehouse_id", label: "領料倉", type: "warehouse", emptyLabel: "（公司的預設倉庫）" },
    { key: "fg_warehouse_id", label: "入庫倉", type: "warehouse", emptyLabel: "（公司的預設倉庫）" },
    { key: "subcontract", label: "委外加工", type: "checkbox", sendIfChanged: true, hint: "選了主件後依主件的補貨方式勾選，可以再改。" },
    {
      key: "supplier_id",
      label: "委外供應商",
      type: "supplier",
      emptyLabel: "（商品的預設供應商）",
      errorCodes: ["supplier_required"],
      hint: "不選的話用主件的預設供應商。",
      visibleIf: ({ form }) => isSubcontract(form),
    },
    { key: "subcontract_unit_price_minor", label: "加工單價（元，未稅）", type: "money", visibleIf: ({ form }) => isSubcontract(form) },
    NOTES_FIELD,
  ],
  columns: [],
  lines: "custom",
  createActions: WORK_ORDER_CREATES,
  // 後端說委外工單要選供應商（主件依補貨方式成為委外、又沒有預設供應商）：勾起委外加工，讓標紅的供應商欄位出現
  onError: (code, set) => {
    if (code === "supplier_required") set("subcontract", true);
  },
  onLoad: (doc) => {
    materials.value = toRows(materialList(doc));
    materialsSnap.value = rowsKey(materials.value);
  },
  extraDirty: () => rowsKey(materials.value) !== materialsSnap.value,
  /** 用料：新工單有填才送（沒填由後端依使用中的 BOM 帶入）；既有工單有改才整份取代。 */
  extraBody: async (creating) => {
    const changed = rowsKey(materials.value) !== materialsSnap.value;
    if (!creating && !changed) return {};
    const resolved = await resolveComponents(materials.value);
    if (typeof resolved === "string") return resolved;
    materials.value = resolved;
    const rows = componentBody(resolved, COLUMNS, "item_id", DEFAULTS);
    if (typeof rows === "string") return rows;
    if (creating && rows.length === 0) return {};
    if (rows.length === 0) return "請至少填一項用料。";
    return { materials: rows };
  },
};

const completeReason = ref("");
async function completeWithReason(run: (verb: string, body?: Record<string, unknown>) => Promise<boolean>): Promise<void> {
  const reason = completeReason.value.trim();
  if (!reason) return;
  if (await run("complete", { reason })) completeReason.value = "";
}
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="要生產多少、用哪些料。下達後才能領料與完工入庫；勾選委外加工時，材料發到協力廠，由協力廠加工後入庫。">
    <template #lines="{ doc, editable }">
      <section class="ppage__section" data-testid="wo-materials-section">
        <h2 class="ppage__section-title">用料</h2>
        <template v-if="editable">
          <p v-if="!doc" class="ppage__meta">不填的話，依主件目前使用中的 BOM 帶入。勾選「倒扣料」的材料在完工入庫時自動扣料，不必另外領料。</p>
          <ComponentLines v-model="materials" :columns="COLUMNS" :defaults="DEFAULTS" prefix="mat" />
        </template>
        <div class="erp-scroll" v-else-if="doc">
          <table class="erp-lines" data-testid="wo-materials">
            <thead>
              <tr>
                <th>材料</th>
                <th>倒扣料</th>
                <th>應領</th>
                <th>已領</th>
                <th>已退</th>
                <th v-if="doc.subcontract === true">已發料到協力廠</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(m, i) in materialList(doc)" :key="m.id">
                <td>{{ itemLabel(m.item_code, m.item_name) }}<template v-if="m.unit">（{{ m.unit }}）</template></td>
                <td>{{ m.backflush ? "是" : "否" }}</td>
                <td class="num" :data-testid="`mat-required-${i}`">{{ fmtQty(String(m.required_qty)) }}</td>
                <td class="num" :data-testid="`mat-issued-${i}`">{{ fmtQty(String(m.issued_qty)) }}</td>
                <td class="num" :data-testid="`mat-returned-${i}`">{{ fmtQty(String(m.returned_qty)) }}</td>
                <td v-if="doc.subcontract === true" class="num" :data-testid="`mat-sent-${i}`">{{ fmtQty(String(m.sent_qty)) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="doc && typeof doc.completed_qty === 'string'" class="ppage__meta" data-testid="wo-progress">
          已完工 {{ fmtQty(String(doc.completed_qty)) }}／{{ fmtQty(String(doc.planned_qty ?? "")) }}
        </p>
      </section>
    </template>
    <template #actions="{ run, busy, errorCode }">
      <form v-if="errorCode === 'complete_reason_required'" class="ppage__form" novalidate data-testid="wo-complete-reason" @submit.prevent="completeWithReason(run)">
        <label class="field erp-field--bad">
          <span class="field__label">提前完工的原因 *</span>
          <input v-model="completeReason" type="text" maxlength="200" aria-invalid="true" data-testid="wo-complete-reason-input" />
        </label>
        <button type="submit" class="btn" :disabled="busy || !completeReason.trim()">填好原因後完工</button>
      </form>
    </template>
  </DocWorkbench>
</template>
