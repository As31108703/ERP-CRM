import { ref } from "vue";
import type { DocOut } from "../../../api/types";
import type { DocConfig, HeaderField } from "../../shared/production/docConfig";
import { DATE_FIELD, NOTES_FIELD } from "../../shared/production/docColumns";
import { fmtQty, isQty } from "../../shared/production/qty";
import { itemLabel } from "./mfgApi";

/** 領料單與退料單的一列：對應工單的一項用料（`wo_material_id`），只改數量與批號。 */
export interface MaterialQtyRow {
  key: string;
  wo_material_id: string;
  text: string;
  unit: string;
  qty: string;
  lot_no: string;
}

let counter = 0;
function toRow(raw: Record<string, unknown>): MaterialQtyRow {
  counter += 1;
  return {
    key: `mq-${counter}`,
    wo_material_id: typeof raw.wo_material_id === "string" ? raw.wo_material_id : "",
    text: itemLabel(raw.item_code, raw.item_name) || itemLabel(raw.code, raw.name),
    unit: typeof raw.unit === "string" ? raw.unit : "",
    qty: raw.qty === null || raw.qty === undefined ? "" : fmtQty(String(raw.qty)),
    lot_no: typeof raw.lot_no === "string" ? raw.lot_no : "",
  };
}

/** 同一項材料再加一列（例如退料時領自兩個批號）：數量與批號空白，由使用者填。 */
export function splitRow(r: MaterialQtyRow): MaterialQtyRow {
  counter += 1;
  return { ...r, key: `mq-${counter}`, qty: "", lot_no: "" };
}

const key = (rows: MaterialQtyRow[]): string => JSON.stringify(rows.map((r) => [r.wo_material_id, r.qty, r.lot_no]));

/**
 * 領料單、退料單的共同設定：只能由工單建立（後端帶入數量），明細是工單的用料，
 * 草稿時可以改數量、批號或刪掉不領的列；有改才整份取代 `lines: [{wo_material_id, qty, lot_no}]`。
 */
export function useMaterialDoc(opts: { base: string; kind: string; title: string; path: string; warehouseLabel: string; extraFields?: HeaderField[]; titleOf?: (doc: DocOut) => string }) {
  const rows = ref<MaterialQtyRow[]>([]);
  const snap = ref("");
  const cfg: DocConfig = {
    base: opts.base,
    kind: opts.kind,
    title: opts.title,
    titleOf: opts.titleOf,
    path: opts.path,
    writePermission: "manufacturing:write",
    headerFields: [DATE_FIELD, { key: "warehouse_id", label: opts.warehouseLabel, type: "warehouse", emptyLabel: "（依工單）" }, ...(opts.extraFields ?? []), NOTES_FIELD],
    columns: [],
    lines: "custom",
    noCreate: true,
    onLoad: (doc: DocOut | null) => {
      rows.value = (doc?.lines ?? []).map(toRow);
      snap.value = key(rows.value);
    },
    extraDirty: () => key(rows.value) !== snap.value,
    extraBody: (creating) => {
      if (!creating && key(rows.value) === snap.value) return {};
      if (!rows.value.length) return "請至少保留一項材料。";
      const lines: Record<string, unknown>[] = [];
      for (let i = 0; i < rows.value.length; i++) {
        const r = rows.value[i];
        const q = r.qty.trim();
        if (!isQty(q, true)) return `第 ${i + 1} 列的數量要是大於 0 的數字（最多 4 位小數）。`;
        const line: Record<string, unknown> = { wo_material_id: r.wo_material_id, qty: q };
        if (r.lot_no.trim()) line.lot_no = r.lot_no.trim();
        lines.push(line);
      }
      return { lines };
    },
  };
  return { cfg, rows };
}
