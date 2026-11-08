"""會計模組匯入時的登記。

- 建立公司的掛鉤 `"erp.accounting"`：公司啟用 `accounting` 時，在建立公司的同一個交易寫入
  會計設定，接著依設定的 `coa_template` 建立範本科目與系統角色（`coa.bootstrap`）。
  公司模組不 import 會計，由這裡登記。
- 模組 `accounting` 的 ModuleSpec 在 `erp.modules` 登錄（與其他正式版模組相同）。
"""

from datetime import datetime

from sqlmodel import Session

from src.modules.company import hooks
from src.modules.erp.accounting import settings
from src.modules.erp.accounting.coa import bootstrap
from src.platform.context import WorkspaceRow

MODULE = "accounting"
HOOK_NAME = "erp.accounting"


def _on_company_created(db: Session, company: WorkspaceRow, now: datetime) -> None:
    if MODULE not in company.modules:
        return
    settings.create_for_company(db, company, now)
    db.flush()
    bootstrap.create_chart(db, company.id, settings.get(db, company.id).coa_template, now)


hooks.register(HOOK_NAME, _on_company_created)
