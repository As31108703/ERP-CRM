"""正式版電子發票（子專案 4）。只在正式模式提供，模擬模式沒有這些路徑與命令。

- `module`：匯入時的登記（ModuleSpec、建立公司的掛鉤 `"einvoice.settings"`、稽核目標名詞）；
- `entity`：資料列（設定、字軌、發票與明細、折讓、作廢與註銷、通路發票模式、試開、平台提醒）；
- `periods`：發票期別（民國年＋雙數月）、存證期限與作廢期限（臺灣時區）；
- `providers`：加值中心轉接器的介面、模擬加值中心與工廠；
- `request_mapping`、`handler`：子專案 2 發票請求 → 發票（處理器在 `module` 匯入時註冊）；
- `issuing`、`jobs`、`events`：送出工作（開始 → 呼叫加值中心 → 記錄結果）、存證查詢、回呼子專案 2
  與事件 `invoice.issued`；
- `adjust`、`adjustments`、`voiding`、`allowances`：作廢、註銷重開與折讓的規則（集中在
  `adjust`）、退回（調整請求）的處理、作廢與註銷重開、折讓與折讓作廢（Task 5）；
- `api`、`router`：給其他子專案的唯讀介面、發票狀態查詢，以及作廢、註銷重開、折讓的 HTTP。
- `settings_service`、`trial`、`backlog`、`settings_router`（Task 8）：設定精靈（賣方資料、加值中心
  金鑰、連線測試、試開、啟用、暫停與恢復）與啟用前累積的發票。
- `tracks`、`channel_modes`（Task 9）：字軌的同步、新增與剩餘號碼推估；通路的發票責任規則
  （`api.responsibility`）與只能新增的通路發票模式設定。
"""
