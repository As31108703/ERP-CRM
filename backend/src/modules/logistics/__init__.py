"""正式版物流（子專案 5）：物流帳號、託運單、貨態與選店。

- `module`：模組登錄（Task 3）與轉接器登記；`entity`：資料列、狀態與事件名稱；
- `adapters`：物流轉接器介面與沒有 API 的 `manual`、`tcat`、`hct`、`platform`；
- `accounts`：物流帳號；`consignments`：帶回託運單號、作廢、貨態、出貨頁讀取；
- `order_ref`：訂單編號 → 本系統訂單；`tracking_import`：託運單號檔案；
- `platform_sync`：平台物流隨平台訂單同步；`labels`：白話名稱與官方查詢頁；`router`：HTTP。
"""
