"""給其他子專案呼叫的往來對象介面（子專案 6 搬遷、帳單；裁定 R-17）。

- `match_parties(db, company_id, collection, *, codes, tax_ids)`：以權威鍵整批比對同一集合
  （`customers`／`suppliers`）的往來對象：編號以 `inventory.normalize_code`（與
  `party_trade_profile.code_key` 相同的正規化）、統一編號只留數字後完全相符。名稱一律不比對。
  已封存的對象照常回傳（`archived=True`）：它的編號與統一編號仍被佔用，由呼叫端決定怎麼處理。
- 新建與修改走 `service.create_customer`／`create_supplier`／`update_customer`／`update_supplier`。
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import or_, select
from sqlmodel import Session

from src.core.text import digits_only
from src.modules.crm.entity import CrmRecordRow
from src.modules.erp.inventory.codes import normalize_code
from src.modules.erp.parties.entity import ProfileRow

__all__ = ["PartyMatches", "PartyRef", "match_parties"]


@dataclass(frozen=True)
class PartyRef:
    party_id: uuid.UUID
    code: str
    tax_id: str | None
    archived: bool
    # crm 紀錄的 row_version（`update_customer`／`update_supplier` 的版本）
    row_version: int


@dataclass
class PartyMatches:
    """`by_code` 的鍵是正規化後的編號（`normalize_code`），`by_tax_id` 的鍵是只留數字的統一編號。"""

    by_code: dict[str, PartyRef] = field(default_factory=dict)
    by_tax_id: dict[str, PartyRef] = field(default_factory=dict)


def match_parties(
    db: Session,
    company_id: uuid.UUID,
    collection: str,
    *,
    codes: Iterable[str],
    tax_ids: Iterable[str],
) -> PartyMatches:
    """一次查詢比對所有編號與統一編號（見模組說明）。"""
    code_keys = {k for k in (normalize_code(c) for c in codes) if k}
    tax_keys = {k for k in (digits_only(t) for t in tax_ids) if k}
    out = PartyMatches()
    if not code_keys and not tax_keys:
        return out
    conds = []
    if code_keys:
        conds.append(ProfileRow.code_key.in_(code_keys))
    if tax_keys:
        conds.append(ProfileRow.tax_id.in_(tax_keys))
    stmt = (
        select(ProfileRow, CrmRecordRow.archived_at, CrmRecordRow.row_version)
        .join(
            CrmRecordRow,
            (CrmRecordRow.workspace_id == ProfileRow.company_id)
            & (CrmRecordRow.id == ProfileRow.party_id),
        )
        .where(ProfileRow.company_id == company_id, ProfileRow.collection == collection)
        .where(or_(*conds))
    )
    for profile, archived_at, row_version in db.execute(stmt):
        ref = PartyRef(
            profile.party_id, profile.code, profile.tax_id, archived_at is not None, row_version
        )
        if profile.code_key in code_keys:
            out.by_code[profile.code_key] = ref
        if profile.tax_id is not None and profile.tax_id in tax_keys:
            out.by_tax_id[profile.tax_id] = ref
    return out
