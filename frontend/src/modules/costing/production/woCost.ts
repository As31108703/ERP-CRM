import type { CostColumns } from "../../../api/types";

/** 工單成本四欄的欄名（料、工、費、委外），順序同後端 `cst_wo_cost` 的欄位。 */
export const COST_PARTS: { key: keyof CostColumns; head: string }[] = [
  { key: "material", head: "料" },
  { key: "labor", head: "工" },
  { key: "overhead", head: "費" },
  { key: "subcontract", head: "委外" },
];

/** 四欄合計（分）；後端給的是單一數字時直接用。 */
export function costTotal(v: CostColumns | number | null | undefined): number {
  if (typeof v === "number") return v;
  if (!v) return 0;
  return COST_PARTS.reduce((s, p) => s + (typeof v[p.key] === "number" ? v[p.key] : 0), 0);
}

/** 單一欄（分）；缺值為 0。 */
export function costPart(v: CostColumns | null | undefined, key: keyof CostColumns): number {
  return v && typeof v[key] === "number" ? v[key] : 0;
}

/** 「YYYYMM」或 input[type=month] 的「YYYY-MM」→ 後端的「YYYYMM」；格式不對回傳空字串。 */
export function toYyyymm(s: string): string {
  const m = /^(\d{4})-?(\d{2})$/.exec(s.trim());
  return m ? `${m[1]}${m[2]}` : "";
}

/** 「YYYYMM」→「YYYY 年 M 月」。 */
export function monthLabel(yyyymm: string): string {
  return /^\d{6}$/.test(yyyymm) ? `${yyyymm.slice(0, 4)} 年 ${Number(yyyymm.slice(4))} 月` : yyyymm;
}
