"""撥款報表進件（子專案 5）：平台撥款報表的解析與預檢，寫入子專案 3 的撥款資料。

- `module`：模組登錄（Task 3）。
- `parsers`：各平台撥款報表 → `PayoutStatementIn`（報表欄名寫在各通路轉接器）。
- `kinds`：檔案匯入框架的匯入種類（預檢、確認時呼叫 `recon.api.ingest_payout_statement`）。
- `router`：`/api/v1/settlement-inbox/imports` 上傳與預檢摘要（Task 14）。
- `entity`：`settlement_import`（一次匯入一列，不存撥款明細）。
"""
