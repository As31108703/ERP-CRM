"""月結、鎖定與重新開啟（子專案 3 Task 13，細部設計 §5.9）。

- `preconditions`：月結前置條件掛鉤（藍圖 #66），其他模組登記的檢查列在月結第 1 步；
- `checks`：各步驟的檢查（步驟畫面與結帳命令共用）；
- `month`：步驟登記（`register_step`）、重新開啟前的確認（`register_reopen_check`）、
  結帳、重新開啟、勾選「日後處理」、月份清單與 `close_progress`；
- `router`：`/api/v1/accounting/closing` 與命令 `period.lock`、`period.reopen`、`period.ack`。
"""
