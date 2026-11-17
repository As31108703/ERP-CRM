"""未沖項目清單與自動勾選建議。

- `open_items(db, company_id, side, party_kind, party_id, status, today)`：收款、付款畫面上
  可以勾選的項目——應收是借方項目、應付是貸方項目（`side` 與方向一致的那一邊），依到期日
  （沒有時用單據日期）、單據日期、建立順序由舊到新；`party_kind is None` 時是沒有往來對象的
  項目（付給「其他」）；
- `suggest_allocations(db, company_id, side, party_kind, party_id, amount)`：同樣的順序，由舊到新
  依序沖滿，直到金額用完；
- `suggest(…, amount, fee, allocated, method=None)`：HTTP 的 `{items, usable, excess_label}`；
  `method` 不是匯款時匯費不算。可抵金額
  （`usable`）與多出來的錢怎麼記由收款單、付款單自己的規則決定（收款含對方少匯的匯費）。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import func, select
from sqlmodel import Session

from src.modules.erp.accounting.arap import common, payments, receipts
from src.modules.erp.accounting.voucher import open_items as core
from src.modules.erp.accounting.voucher.entity import OpenItemRow

STATUSES = (core.OPEN, core.SETTLED)


def document_dc(side: str) -> str:
    """要收（付）的項目在哪一邊：應收是借方、應付是貸方。"""
    return "debit" if side == core.RECEIVABLE else "credit"


def _rows(
    db: Session,
    company_id: uuid.UUID,
    side: str,
    party_kind: str | None,
    party_id: uuid.UUID | None,
    status: str | None,
) -> list[OpenItemRow]:
    stmt = select(OpenItemRow).where(
        OpenItemRow.company_id == company_id,
        OpenItemRow.side == side,
        OpenItemRow.dc == document_dc(side),
    )
    if party_kind is None:
        stmt = stmt.where(OpenItemRow.party_id.is_(None))  # type: ignore[union-attr]
    else:
        stmt = stmt.where(OpenItemRow.party_kind == party_kind, OpenItemRow.party_id == party_id)
    if status is not None:
        stmt = stmt.where(OpenItemRow.status == status)
    stmt = stmt.order_by(
        func.coalesce(OpenItemRow.due_date, OpenItemRow.doc_date),
        OpenItemRow.doc_date,
        OpenItemRow.created_at,
        OpenItemRow.id,
    )
    return list(db.execute(stmt).scalars())


def item_out(item: OpenItemRow, today: date) -> dict[str, Any]:
    due = item.due_date or item.doc_date
    return {
        "id": str(item.id),
        "doc_kind": item.doc_kind,
        "doc_id": str(item.doc_id) if item.doc_id is not None else None,
        "doc_no": item.doc_no,
        "invoice_no": item.invoice_no,
        "doc_date": item.doc_date.isoformat(),
        "due_date": item.due_date.isoformat() if item.due_date is not None else None,
        "amount": item.amount,
        "open_amount": item.open_amount,
        "overdue": item.status == core.OPEN and due < today,
    }


def open_items(
    db: Session,
    company_id: uuid.UUID,
    side: str,
    party_kind: str | None,
    party_id: uuid.UUID | None,
    status: str | None,
    today: date,
) -> list[dict[str, Any]]:
    rows = _rows(db, company_id, side, party_kind, party_id, status)
    return [item_out(row, today) for row in rows]


def suggest_allocations(
    db: Session,
    company_id: uuid.UUID,
    side: str,
    party_kind: str | None,
    party_id: uuid.UUID | None,
    amount: int,
) -> list[dict[str, Any]]:
    """由舊到新依序沖滿，直到金額用完：`[{open_item_id, amount}]`。"""
    out: list[dict[str, Any]] = []
    left = amount
    for item in _rows(db, company_id, side, party_kind, party_id, core.OPEN):
        if left <= 0:
            break
        take = min(left, item.open_amount)
        if take > 0:
            out.append({"open_item_id": str(item.id), "amount": take})
            left -= take
    return out


def suggest(
    db: Session,
    company_id: uuid.UUID,
    side: str,
    party_kind: str | None,
    party_id: uuid.UUID | None,
    *,
    amount: int,
    fee: int,
    allocated: int | None,
    method: str | None = None,
) -> dict[str, Any]:
    spec = receipts.SPEC if side == core.RECEIVABLE else payments.SPEC
    # 只有匯款會有匯費；呼叫端給了別的方式時匯費不算（沒給方式時照舊計入）
    if method is not None and method != common.BANK:
        fee = 0
    usable = spec.usable(amount, fee)
    if allocated is None:
        items = suggest_allocations(db, company_id, side, party_kind, party_id, usable)
        used = sum(i["amount"] for i in items)
    else:
        items = []
        used = allocated
    label = None
    if party_id is not None and used <= usable:
        excess = usable - used
        label = (
            receipts.excess_text(excess)
            if side == core.RECEIVABLE
            else payments.excess_text(excess)
        )
    return {"items": items, "usable": usable, "excess_label": label}
