"""正式版進銷存與製造（子專案 2）。模擬模組一行都不改，正式版的程式都在這個套件。

- `routers.ROUTERS`：只在正式模式掛上的 router；
- `modules`：以 `registry.register_production` 登錄正式版的 inventory、purchasing、sales、retail；
- `date_guard`：單據日期檢查（開帳日、成本結算，之後的子專案以 `register` 加入）；
- `common`：單號、數量、金額、單據共同欄位與 HTTP 形狀、開帳日設定、成本欄位可見性。
"""
