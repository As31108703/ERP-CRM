"""會計科目表（細部設計 §5.2）。

- `roles`：系統角色（產品規則）；
- `templates`：官方《商業會計項目表》（`official/`）與中小企業精選範本；
- `entity`：科目、角色所在、銀行帳戶的資料列；
- `bootstrap`：建立公司時依範本建立科目與角色；
- `service`：角色查詢、子科目、科目命令與科目表輸出；
- `bank_accounts`：銀行帳戶的命令（自動建立 `bank` 角色母科目的子科目）；
- `router`：`/api/v1/accounting/accounts…`、`/api/v1/accounting/bank-accounts…`。

匯入時執行範本的啟動檢查（`templates.check`），範本與官方表或角色不符時拒絕啟動。
"""

from src.modules.erp.accounting.coa import templates as _templates

_templates.check()
