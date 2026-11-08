"""自動入帳（細部設計 §5.4）：子專案 2 的業務事件 → 自動傳票，與「入帳待處理」。

- `entity`：`acc_posting_log`（每個事件一列，事件 id 唯一）；
- `rules`：每種事件的入帳規則（純函式，不讀資料庫）與事件的白話名稱；
- `names`：呼叫規則前查好的名稱（客戶、供應商、門市、通路帳號、原出貨單號）與其他資料；
- `summaries`：摘要用的金額與日期格式；
- `engine`：`post_event`、`retry`、`complete_manually`、`register_after`；
- `consumer`：事件讀取方 `accounting.posting`（系統身分，代表觸發的人；那個人已不在公司時
  改以純系統身分入帳）；
- `router`：`/api/v1/accounting/posting/…`（入帳待處理、重新入帳、手動完成）。
"""
