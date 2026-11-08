"""銀行對帳（子專案 3 Task 15）：對帳單匯入、自動比對、人工處理與銀行調節表。

- `entity`：`acc_bank_statement`、`acc_bank_line`、`acc_bank_suggestion`；
- `links`：收款、付款、費用單的 `bank_line_id` 檢查與明細的對上／放回（單據模組 import 它，
  它不 import 單據模組，所以這個套件的 `__init__` 不 import 任何東西）；
- `bank_import`：匯入種類 `bank_statement`；`bank_match`：比對規則與建議；
- `bank_resolve`：確認建議、處理與忽略明細；`reconciliation`：銀行調節表與月結第 3 步；
- `sources`：子專案 2 的資料（出貨單發票號碼、往來對象的銀行帳號）；
- `bank_router`：HTTP（由 `erp.routers` 掛上，同時完成上面各項的登記）。
"""
