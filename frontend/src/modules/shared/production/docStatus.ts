/**
 * 單據狀態的中文一律來自後端（`status_label`，由後端自己的狀態定義產生）。
 * 沒有時才顯示原狀態碼，前端不另存一份狀態名稱表。
 */
export function statusText(doc: { status: string; status_label?: unknown }): string {
  if (typeof doc.status_label === "string" && doc.status_label) return doc.status_label;
  return doc.status;
}
