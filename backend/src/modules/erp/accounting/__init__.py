"""正式版會計（子專案 3）。只在正式模式掛上，模擬模式沒有這些路徑與命令。

- `module`：匯入時的登記（建立公司的掛鉤 `"erp.accounting"`；之後的 Task 在這裡加入單據日期
  檢查與成本結算的掛鉤）；
- `settings`：每家公司一列的會計設定（科目表範本、會計年度開始月份、營業稅申報週期）；
- `settings_router`：`GET|PATCH /api/v1/accounting/settings`；
- `api`：給其他模組呼叫的介面（例如總帳期間是否已鎖定）。

模組 `accounting` 的 ModuleSpec 在 `erp.modules` 與其他正式版模組一起登錄。
"""
