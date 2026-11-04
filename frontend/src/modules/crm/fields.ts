import type { FormField } from "../../ui/FormDialog.vue";

/**
 * 正式模式客戶管理的欄位：新增與編輯表單直接使用，操作紀錄的欄位名稱也從這裡取（同一個來源）。
 * 電話、Email 與聯絡人的姓名是個資，操作紀錄只顯示「已變更」。
 */
export const CUSTOMER_FIELDS: FormField[] = [
  { name: "name", label: "客戶名稱", required: true, maxlength: 200 },
  { name: "phone", label: "電話", maxlength: 50 },
  { name: "email", label: "Email", type: "email", maxlength: 200 },
  { name: "notes", label: "備註", type: "textarea", maxlength: 2000 },
];

export const CONTACT_FIELDS: FormField[] = [
  { name: "name", label: "姓名", required: true, maxlength: 200 },
  { name: "customer_id", label: "所屬客戶", type: "select" },
  { name: "phone", label: "電話", maxlength: 50 },
  { name: "email", label: "Email", type: "email", maxlength: 200 },
  { name: "notes", label: "備註", type: "textarea", maxlength: 2000 },
];

/** 封存與還原寫入的欄位。 */
export const ARCHIVE_FIELD: FormField = { name: "archived_at", label: "封存狀態" };

export const CRM_COLLECTIONS = {
  customers: { kind: "customer", noun: "客戶", fields: CUSTOMER_FIELDS },
  contacts: { kind: "contact", noun: "聯絡人", fields: CONTACT_FIELDS },
} as const;

export type CrmCollection = keyof typeof CRM_COLLECTIONS;
