"""銀行比對用到的子專案 2 資料（只讀，權威鍵）。

- `shipment_invoice_nos(db, company_id, doc_ids)`：這些單據中屬於出貨單的發票號碼
  （`sales.api.shipment_invoice_nos`，「需要子專案 2 補的介面」第 5 項；不是出貨單的 id 不在
  結果中，所以不需要另外知道出貨單的單據種類）。
- `parties_by_account(db, company_id, digits)`：登記這個銀行帳號（只留數字後完全相同）的往來
  對象 id（`party_bank_account`，子專案 2 存的就是只留數字的帳號）。
"""

import uuid

from sqlalchemy import select
from sqlmodel import Session

from src.modules.erp.parties.entity import BankAccountRow
from src.modules.erp.sales import api as sales_api


def shipment_invoice_nos(
    db: Session, company_id: uuid.UUID, doc_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    found = sales_api.shipment_invoice_nos(db, company_id, doc_ids)
    return {doc_id: number for doc_id, number in found.items() if number}


def parties_by_account(db: Session, company_id: uuid.UUID, digits: str) -> list[uuid.UUID]:
    if not digits:
        return []
    stmt = select(BankAccountRow.party_id).where(
        BankAccountRow.company_id == company_id, BankAccountRow.account_no == digits
    )
    return sorted(set(db.execute(stmt).scalars()))
