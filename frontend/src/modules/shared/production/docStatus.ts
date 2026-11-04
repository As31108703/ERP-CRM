/**
 * 單據狀態的中文。後端的 `status_label` 優先；沒有時用這張表（各單據共用的狀態碼）；
 * 都沒有才顯示原狀態碼，所以新增的狀態不會讓畫面壞掉，只是顯示英文。
 */
const STATUS_LABELS: Record<string, string> = {
  draft: "草稿",
  posted: "已過帳",
  voided: "已作廢",
  confirmed: "已確認",
  partially_received: "部分進貨",
  received: "已進貨",
  partially_shipped: "部分出貨",
  shipped: "已出貨",
  closed: "已結案",
  sent: "已送出",
  accepted: "客戶已接受",
  declined: "客戶已拒絕",
  expired: "已過期",
  superseded: "已有新版",
};

export function statusText(doc: { status: string; status_label?: unknown }): string {
  if (typeof doc.status_label === "string" && doc.status_label) return doc.status_label;
  return STATUS_LABELS[doc.status] ?? doc.status;
}
