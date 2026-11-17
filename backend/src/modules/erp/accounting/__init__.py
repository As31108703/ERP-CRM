"""正式版會計（子專案 3）。只在正式模式掛上，模擬模式沒有這些路徑與命令。

- `module`：匯入時的登記（建立公司的掛鉤 `"erp.accounting"`、單據日期檢查 `gl_locked`、成本結算
  的 `period_locked` 掛鉤，並確認傳票核心已登記科目表的掛鉤）；
- `settings`：每家公司一列的會計設定（科目表範本、會計年度開始月份、營業稅申報週期）；
- `settings_router`：`GET|PATCH /api/v1/accounting/settings`；
- `coa`：科目表與銀行帳戶；`voucher`：傳票核心（過帳、沖回、調整、餘額、未沖項目、期間）；
- `opening`：期初餘額與開帳傳票、期初未沖項目；
- `consistency`：會計不變式；
- `api`：給其他模組呼叫的介面（例如總帳期間是否已鎖定、鎖定月份的訊息）。

模組 `accounting` 的 ModuleSpec 在 `erp.modules` 與其他正式版模組一起登錄。
"""
