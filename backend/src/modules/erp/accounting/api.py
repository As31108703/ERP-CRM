"""會計給其他模組呼叫的介面（藍圖 #25、#68 等）。其他模組只 import 這個檔案，不碰會計的內部。

- `period_locked(db, company_id, yyyymm) -> bool`：總帳期間是否已鎖定。目前一律 False；
  傳票與期間鎖定的 Task 實作。
- `chart(db, company_id) -> list[dict]`：科目表（含封存的科目），每列 `id, code, name,
  parent_id, level, category, category_label, normal_side, postable, system_roles,
  system_role（只有一個角色時為它，否則 None）, cost_class, requires_party, explanation,
  template_code, channel_account_id, archived, row_version`。
- `create_account(ctx, code, name, parent_code) -> uuid.UUID`：搬遷精靈用，只新增子科目，
  代碼由呼叫端給，公司內唯一否則 409 `code_taken`；母科目第一次有子科目時的規則與
  `account.create` 相同。
"""

import uuid
from typing import Any

from sqlmodel import Session

from src.modules.erp.accounting.coa import service as _coa
from src.platform.context import CommandContext


def period_locked(_db: Session, _company_id: uuid.UUID, _yyyymm: str) -> bool:
    """總帳期間是否已鎖定（`yyyymm`）。期間鎖定尚未實作前一律 False。"""
    return False


def chart(db: Session, company_id: uuid.UUID) -> list[dict[str, Any]]:
    return _coa.chart(db, company_id)


def create_account(ctx: CommandContext, code: str, name: str, parent_code: str) -> uuid.UUID:
    return _coa.create_coded_child(ctx, code, name, parent_code)
