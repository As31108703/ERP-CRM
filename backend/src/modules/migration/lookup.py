"""搬遷預檢的整批查詢：每種權威鍵一次查完（不逐列查詢），比對只用權威鍵與通用機械正規化
（`inventory.normalize_code`、`normalize_barcode`、手機與統編只留數字、email `casefold`），
不以名稱比對任何資料。

已封存的資料一律照常回傳（`archived=True`）：它的編號、條碼、手機仍被佔用，預檢要說明，
不能當成新資料（否則寫入時才撞到唯一鍵）。

- `warehouses_by_code(db, company_id)`：鍵為 `normalize_code(倉庫代號)`。
- `items_by_code(db, company_id, codes)`：鍵為 `normalize_code(商品編號)`；與
  `inventory.api.match_items` 相同的正規化，但含已封存的商品與修改用的 `row_version`。
- `items_by_barcode(db, company_id, barcodes)`：鍵為 `normalize_barcode(條碼)`。
- `parties_by_code(db, company_id, collection, codes, tax_ids)`：`parties.api.match_parties`。
- `party_contacts(db, company_id, collection)`：「可能重複」用的 email／手機 → 往來對象編號
  （`parties.service.contact_keys`，與 `possible_duplicates` 相同的規則）。
- `bank_owners(db, company_id, accounts)`：（銀行代號, 帳號）（只留數字）→ 帳號所屬往來對象的
  `(party_id, 編號)`。
- `members_by_key(db, company_id, member_nos, phones)`：會員編號（`normalize_code`）與手機
  （只留數字）。
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlmodel import Session

from src.core.text import digits_only
from src.modules.crm.entity import CrmRecordRow
from src.modules.erp.inventory.codes import normalize_barcode, normalize_code
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.modules.erp.parties import api as parties_api
from src.modules.erp.parties.entity import BankAccountRow, ProfileRow
from src.modules.erp.parties.service import contact_keys
from src.modules.erp.retail.entity import MemberRow


@dataclass(frozen=True)
class WarehouseRef:
    id: uuid.UUID
    code: str
    kind: str
    archived: bool
    row_version: int


@dataclass(frozen=True)
class ItemRef:
    id: uuid.UUID
    code: str
    barcode: str | None
    item_type: str
    tax_type: str
    allow_fraction: bool
    lot_tracked: bool
    archived: bool
    row_version: int


@dataclass(frozen=True)
class MemberRef:
    id: uuid.UUID
    member_no: str
    archived: bool
    row_version: int


def warehouses_by_code(db: Session, company_id: uuid.UUID) -> dict[str, WarehouseRef]:
    rows = db.execute(select(WarehouseRow).where(WarehouseRow.workspace_id == company_id))
    return {
        r.code_key: WarehouseRef(r.id, r.code, r.kind, r.archived_at is not None, r.row_version)
        for r in rows.scalars()
    }


def _item_ref(r: ItemRow) -> ItemRef:
    return ItemRef(
        r.id,
        r.code,
        r.barcode,
        r.item_type,
        r.tax_type,
        r.allow_fraction,
        r.lot_tracked,
        r.archived_at is not None,
        r.row_version,
    )


def items_by_code(db: Session, company_id: uuid.UUID, codes: Iterable[str]) -> dict[str, ItemRef]:
    keys = {k for k in (normalize_code(c) for c in codes) if k}
    if not keys:
        return {}
    stmt = select(ItemRow).where(ItemRow.workspace_id == company_id, ItemRow.code_key.in_(keys))
    return {r.code_key: _item_ref(r) for r in db.execute(stmt).scalars()}


def items_by_barcode(
    db: Session, company_id: uuid.UUID, barcodes: Iterable[str]
) -> dict[str, ItemRef]:
    keys = {k for k in (normalize_barcode(b) for b in barcodes) if k}
    if not keys:
        return {}
    stmt = select(ItemRow).where(ItemRow.workspace_id == company_id, ItemRow.barcode.in_(keys))
    return {r.barcode or "": _item_ref(r) for r in db.execute(stmt).scalars()}


def parties_by_code(
    db: Session,
    company_id: uuid.UUID,
    collection: str,
    codes: Iterable[str],
    tax_ids: Iterable[str],
) -> parties_api.PartyMatches:
    return parties_api.match_parties(db, company_id, collection, codes=codes, tax_ids=tax_ids)


@dataclass
class Contacts:
    """正規化後的 email／手機 → 有這個 email／手機的往來對象編號（依建立順序）。"""

    by_email: dict[str, list[str]]
    by_phone: dict[str, list[str]]


def party_contacts(db: Session, company_id: uuid.UUID, collection: str) -> Contacts:
    stmt = (
        select(CrmRecordRow.email, CrmRecordRow.phone, ProfileRow.code)
        .join(
            ProfileRow,
            (ProfileRow.company_id == CrmRecordRow.workspace_id)
            & (ProfileRow.party_id == CrmRecordRow.id),
        )
        .where(CrmRecordRow.workspace_id == company_id, CrmRecordRow.collection == collection)
        .where((CrmRecordRow.email.is_not(None)) | (CrmRecordRow.phone.is_not(None)))
        .order_by(CrmRecordRow.seq)
    )
    out = Contacts({}, {})
    for email, phone, code in db.execute(stmt):
        email_key, phone_key = contact_keys(email, phone)
        if email_key:
            out.by_email.setdefault(email_key, []).append(code)
        if phone_key:
            out.by_phone.setdefault(phone_key, []).append(code)
    return out


def bank_owners(
    db: Session, company_id: uuid.UUID, accounts: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], tuple[uuid.UUID, str]]:
    wanted = set(accounts)
    if not wanted:
        return {}
    stmt = (
        select(
            BankAccountRow.bank_code,
            BankAccountRow.account_no,
            ProfileRow.party_id,
            ProfileRow.code,
        )
        .join(
            ProfileRow,
            (ProfileRow.company_id == BankAccountRow.company_id)
            & (ProfileRow.party_id == BankAccountRow.party_id),
        )
        .where(
            BankAccountRow.company_id == company_id,
            BankAccountRow.account_no.in_({a for _, a in wanted}),
        )
    )
    return {
        (bank, account): (party_id, code)
        for bank, account, party_id, code in db.execute(stmt)
        if (bank, account) in wanted
    }


@dataclass
class MemberMatches:
    by_no: dict[str, MemberRef]
    by_phone: dict[str, MemberRef]


def members_by_key(
    db: Session, company_id: uuid.UUID, member_nos: Iterable[str], phones: Iterable[str]
) -> MemberMatches:
    no_keys = {k for k in (normalize_code(n) for n in member_nos) if k}
    phone_keys = {k for k in (digits_only(p) for p in phones) if k}
    out = MemberMatches({}, {})
    if not no_keys and not phone_keys:
        return out
    stmt = select(MemberRow).where(
        MemberRow.workspace_id == company_id,
        MemberRow.member_no_key.in_(no_keys) | MemberRow.phone_key.in_(phone_keys),
    )
    for r in db.execute(stmt).scalars():
        ref = MemberRef(r.id, r.member_no, r.archived_at is not None, r.row_version)
        if r.member_no_key in no_keys:
            out.by_no[r.member_no_key] = ref
        if r.phone_key is not None and r.phone_key in phone_keys:
            out.by_phone[r.phone_key] = ref
    return out
