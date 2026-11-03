import type { FormField } from "../../ui/FormDialog.vue";

/**
 * 公司與成員頁的欄位定義：表單直接使用，操作紀錄的欄位名稱也從這裡取（不另外維護對照表）。
 */
export const COMPANY_FIELDS: FormField[] = [
  { name: "name", label: "公司名稱", required: true, maxlength: 100 },
  { name: "tax_id", label: "統一編號", required: true, hint: "8 位數字，建立後不能修改" },
  { name: "industry", label: "產業", type: "select", required: true },
];

export const MEMBER_FIELDS: FormField[] = [
  { name: "email", label: "Email", type: "email", required: true },
  { name: "roles", label: "角色", required: true },
  { name: "status", label: "成員狀態" },
];

export function fieldOf(fields: readonly FormField[], name: string): FormField {
  const found = fields.find((f) => f.name === name);
  if (!found) throw new Error(`未定義的欄位：${name}`);
  return found;
}
