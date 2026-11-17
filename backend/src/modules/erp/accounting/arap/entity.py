"""應收應付的資料列（migration `20261104000206_acc_arap.sql`）。

收款單、付款單、沖帳單用子專案 2 的單據共同欄位（`docs.DocHeader`／`DocLine`）；支票不是單據，
以 `company_id` 為公司欄位（與其他會計資料表相同）。
"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, Column, Date
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.docs import DocHeader, DocLine
from src.modules.erp.common.master import tz


class ReceiptRow(DocHeader, table=True):
    __tablename__ = "acc_receipt"

    party_kind: str
    party_id: uuid.UUID
    method: str
    bank_account_id: uuid.UUID | None = None
    check_no: str | None = None
    check_due_date: date | None = None
    amount: int = Field(sa_type=BigInteger)
    fee: int = Field(default=0, sa_type=BigInteger)
    excess_as: str = "advance"
    bank_line_id: uuid.UUID | None = None


class ReceiptAllocRow(DocLine, table=True):
    __tablename__ = "acc_receipt_alloc"

    open_item_id: uuid.UUID
    amount: int = Field(sa_type=BigInteger)


class PaymentRow(DocHeader, table=True):
    __tablename__ = "acc_payment"

    party_kind: str | None = None
    party_id: uuid.UUID | None = None
    method: str
    bank_account_id: uuid.UUID | None = None
    check_no: str | None = None
    check_due_date: date | None = None
    amount: int = Field(sa_type=BigInteger)
    fee: int = Field(default=0, sa_type=BigInteger)
    bank_line_id: uuid.UUID | None = None


class PaymentAllocRow(DocLine, table=True):
    __tablename__ = "acc_payment_alloc"

    open_item_id: uuid.UUID
    amount: int = Field(sa_type=BigInteger)


class SettlementRow(DocHeader, table=True):
    __tablename__ = "acc_settlement"

    kind: str
    party_kind: str
    party_id: uuid.UUID
    difference_reason: str | None = None
    reason: str | None = None
    attachment_ids: list[Any] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))


class SettlementItemRow(DocLine, table=True):
    __tablename__ = "acc_settlement_item"

    open_item_id: uuid.UUID
    dc: str
    amount: int = Field(sa_type=BigInteger)


class CheckRow(SQLModel, table=True):
    __tablename__ = "acc_check"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    direction: str
    check_no: str
    due_date: date = Field(sa_column=Column(Date, nullable=False))
    amount: int = Field(sa_type=BigInteger)
    party_kind: str
    party_id: uuid.UUID
    status: str = "holding"
    receipt_id: uuid.UUID | None = None
    payment_id: uuid.UUID | None = None
    cleared_voucher_id: uuid.UUID | None = None
    bounced_voucher_id: uuid.UUID | None = None
    bank_account_id: uuid.UUID | None = None
    settled_on: date | None = Field(default=None, sa_column=Column(Date, nullable=True))
    bounce_reason: str | None = None
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
