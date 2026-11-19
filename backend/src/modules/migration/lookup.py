"""搬遷預檢的整批查詢：每種權威鍵一次查完（不逐列查詢），比對只用權威鍵與通用機械正規化
（`inventory.normalize_code`、`normalize_barcode`、手機與統編只留數字、email `casefold`），
不以名稱比對任何資料。

已封存的資料一律照常回傳（`archived=True`）：它的編號、條碼、手機仍被佔用，預檢要說明，
不能當成新資料（否則寫入時才撞到唯一鍵）。

- `warehouses_by_code(db, company_id)`：鍵為 `normalize_code(倉庫代號)`（依建立順序）。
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
- `pending_item_codes(db, company_id, now)`：本公司還沒確認（`checked`／`needs_mapping`／
  `committing`，未過期）的商品搬遷批次裡會寫入的列（沒有略過、不是 error）的商品編號
  （`normalize_code`）。
- `lot_expiries(db, company_id, item_ids)`：既有批號（商品 id, `lot_no_key`）→ 有效期限。
- `posted_opening_keys(db, company_id, item_ids)`：已過帳的庫存期初開帳單明細的
  （倉庫 id, 商品 id, `normalize_code(批號)` 或 None）。
- `opening_item_keys(db, company_id, side, party_ids)`：期初未沖項目的
  （往來對象 id, `normalize_code(單據號碼)`）。
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlmodel import Session

from src.core.text import digits_only
from src.modules.crm.entity import CrmRecordRow
from src.modules.erp.accounting.opening.service import OPEN_ITEM_DOC_KIND
from src.modules.erp.accounting.voucher.entity import OpenItemRow
from src.modules.erp.common import docs
from src.modules.erp.inventory.codes import normalize_barcode, normalize_code
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.modules.erp.inventory.ledger_entity import LotRow, OpeningLineRow, OpeningRow
from src.modules.erp.parties import api as parties_api
from src.modules.erp.parties.entity import BankAccountRow, ProfileRow
from src.modules.erp.parties.service import contact_keys
from src.modules.erp.retail.entity import MemberRow
from src.platform.fileimport import service as fileimport_service
from src.platform.fileimport.entity import ImpBatchRow, ImpRowRow


@dataclass(frozen=True)
class WarehouseRef:
    id: uuid.UUID
    code: str
    kind: str
    archived: bool
    row_version: int
    name: str = ""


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
    rows = db.execute(
        select(WarehouseRow)
        .where(WarehouseRow.workspace_id == company_id)
        .order_by(WarehouseRow.seq)  # type: ignore[arg-type]
    )
    return {
        r.code_key: WarehouseRef(
            r.id, r.code, r.kind, r.archived_at is not None, r.row_version, r.name
        )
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


# 還沒確認的商品批次（裁定：期初庫存不能預設別的批次之後會成功）
PENDING_ITEM_STATUSES = (
    fileimport_service.CHECKED,
    fileimport_service.NEEDS_MAPPING,
    fileimport_service.COMMITTING,
)
ITEM_KIND = "migration.item"


def pending_item_codes(db: Session, company_id: uuid.UUID, now: datetime) -> set[str]:
    stmt = (
        select(ImpRowRow.values["code"].astext)
        .join(ImpBatchRow, ImpBatchRow.id == ImpRowRow.batch_id)  # type: ignore[arg-type]
        .where(
            # 只算會寫入的列：略過的與 error 的列不會匯入（`level` 為 null 是還沒預檢的列）
            ImpRowRow.skipped.is_(False),  # type: ignore[attr-defined]
            ImpRowRow.level.is_distinct_from("error"),  # type: ignore[union-attr]
            ImpBatchRow.company_id == company_id,
            ImpBatchRow.kind == ITEM_KIND,
            ImpBatchRow.status.in_(PENDING_ITEM_STATUSES),  # type: ignore[attr-defined]
            # 未確認的批次 7 天後視同不存在（`committing` 已確認，不會過期）
            (ImpBatchRow.status == fileimport_service.COMMITTING)
            | (ImpBatchRow.created_at > now - fileimport_service.RETENTION),
        )
    )
    return {k for k in (normalize_code(c) for c in db.execute(stmt).scalars() if c) if k}


OpeningKey = tuple[uuid.UUID, uuid.UUID, str | None]


def posted_opening_keys(
    db: Session, company_id: uuid.UUID, item_ids: Iterable[uuid.UUID]
) -> set[OpeningKey]:
    ids = set(item_ids)
    if not ids:
        return set()
    stmt = (
        select(OpeningLineRow.warehouse_id, OpeningLineRow.item_id, OpeningLineRow.lot_no)
        .join(
            OpeningRow,
            (OpeningRow.workspace_id == OpeningLineRow.workspace_id)
            & (OpeningRow.id == OpeningLineRow.doc_id),
        )
        .where(
            OpeningLineRow.workspace_id == company_id,
            OpeningLineRow.item_id.in_(ids),  # type: ignore[attr-defined]
            OpeningRow.status == docs.POSTED,
        )
    )
    return {
        (warehouse_id, item_id, normalize_code(lot_no) if lot_no else None)
        for warehouse_id, item_id, lot_no in db.execute(stmt)
    }


def opening_item_keys(
    db: Session, company_id: uuid.UUID, side: str, party_ids: Iterable[uuid.UUID]
) -> set[tuple[uuid.UUID, str]]:
    ids = set(party_ids)
    if not ids:
        return set()
    stmt = select(OpenItemRow.party_id, OpenItemRow.doc_no).where(
        OpenItemRow.company_id == company_id,
        OpenItemRow.doc_kind == OPEN_ITEM_DOC_KIND,
        OpenItemRow.origin_voucher_line_id.is_(None),  # type: ignore[union-attr]
        OpenItemRow.side == side,
        OpenItemRow.party_id.in_(ids),  # type: ignore[union-attr]
    )
    return {
        (party_id, normalize_code(doc_no))
        for party_id, doc_no in db.execute(stmt)
        if party_id is not None and doc_no
    }


def lot_expiries(
    db: Session, company_id: uuid.UUID, item_ids: Iterable[uuid.UUID]
) -> dict[tuple[uuid.UUID, str], date | None]:
    ids = set(item_ids)
    if not ids:
        return {}
    stmt = select(LotRow.item_id, LotRow.lot_no_key, LotRow.expiry_date).where(
        LotRow.workspace_id == company_id,
        LotRow.item_id.in_(ids),  # type: ignore[attr-defined]
    )
    return {(item_id, key): expiry for item_id, key, expiry in db.execute(stmt)}
