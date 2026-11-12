"""銀行對帳的資料列（migration `20261104000209_acc_bank_statement.sql`）。"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, Column, Date, FetchedValue
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz

UNMATCHED = "unmatched"
MATCHED = "matched"
IGNORED = "ignored"


def _seq() -> Column:  # type: ignore[type-arg]
    return Column(BigInteger, server_default=FetchedValue(), nullable=False)


class BankStatementRow(SQLModel, table=True):
    __tablename__ = "acc_bank_statement"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    seq: int | None = Field(default=None, sa_column=_seq())
    bank_account_id: uuid.UUID
    period_from: date = Field(sa_column=Column(Date, nullable=False))
    period_to: date = Field(sa_column=Column(Date, nullable=False))
    opening_balance: int = Field(sa_type=BigInteger)
    closing_balance: int = Field(sa_type=BigInteger)
    file_sha256: str
    file_name: str
    batch_id: uuid.UUID | None = None
    line_count: int = 0
    imported_by: uuid.UUID | None = None
    imported_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class BankLineRow(SQLModel, table=True):
    __tablename__ = "acc_bank_line"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    seq: int | None = Field(default=None, sa_column=_seq())
    statement_id: uuid.UUID
    bank_account_id: uuid.UUID
    line_no: int
    txn_date: date = Field(sa_column=Column(Date, nullable=False))
    # 整數元，存入為正、支出為負
    amount: int = Field(sa_type=BigInteger)
    balance: int | None = Field(default=None, sa_type=BigInteger)
    summary: str | None = None
    memo: str | None = None
    counterparty_account: str | None = None
    bank_txn_no: str | None = None
    line_key: str
    status: str = UNMATCHED
    # 對上的單據（`acc_receipt`／`acc_payment`／`acc_expense`）或傳票（`acc_voucher`）
    matched_kind: str | None = None
    matched_id: uuid.UUID | None = None
    matched_doc_no: str | None = None
    # 記下這筆錢的傳票（調節表以它判斷帳上的哪些分錄已經出現在對帳單上）
    voucher_id: uuid.UUID | None = None
    transfer_to_bank_account_id: uuid.UUID | None = None
    note: str | None = None
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class BankSuggestionRow(SQLModel, table=True):
    __tablename__ = "acc_bank_suggestion"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    line_id: uuid.UUID
    rule_order: int
    kind: str
    confidence: str
    open_item_ids: list[Any] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    doc_kind: str | None = None
    doc_id: uuid.UUID | None = None
    statement_id: uuid.UUID | None = None
    label: str
    reason: str
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
