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


# --- 平台撥款（Task 16，migration `20261104000210_acc_payout.sql`） ----------------------------


class PayoutStatementRow(SQLModel, table=True):
    """撥款資料的一個版本（只能新增）。"""

    __tablename__ = "acc_payout_statement"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    seq: int | None = Field(default=None, sa_column=_seq())
    channel_account_id: uuid.UUID
    kind: str
    statement_key: str
    version: int
    supersedes_id: uuid.UUID | None = None
    period_from: date = Field(sa_column=Column(Date, nullable=False))
    period_to: date = Field(sa_column=Column(Date, nullable=False))
    payout_date: date | None = Field(default=None, sa_column=Column(Date, nullable=True))
    net_amount: int = Field(sa_type=BigInteger)
    invoice_split: list[Any] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    source: str
    source_ref: str | None = None
    schema_: int = Field(default=1, sa_column=Column("schema", BigInteger, nullable=False))
    content_hash: str
    mismatched_lines: list[Any] = Field(
        default_factory=list, sa_column=Column(JSONB, nullable=False)
    )
    created_by: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class PayoutLineRow(SQLModel, table=True):
    __tablename__ = "acc_payout_line"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    statement_id: uuid.UUID
    line_seq: int
    line_kind: str
    channel_order_no: str | None = None
    gross: int = Field(sa_type=BigInteger)
    fees: list[Any] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    net: int = Field(sa_type=BigInteger)
    detail: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))


class PayoutMatchRow(SQLModel, table=True):
    """撥款入帳（確認一次一列；重做時填 `reversed_at`）。"""

    __tablename__ = "acc_payout_match"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    statement_id: uuid.UUID
    voucher_id: uuid.UUID | None = None
    resolutions: list[Any] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    lines: list[Any] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    confirmed_by: uuid.UUID | None = None
    confirmed_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    reversed_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    reversal_voucher_id: uuid.UUID | None = None


class ChannelSettlementRow(SQLModel, table=True):
    __tablename__ = "acc_channel_settlement"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    channel_account_id: uuid.UUID
    yyyymm: str
    total: int = Field(sa_type=BigInteger)
    invoice_split: list[Any] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    statement_key: str
    payout_statement_id: uuid.UUID | None = None
    request_id: int | None = Field(default=None, sa_type=BigInteger)
    created_by: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class FeeInputPendingRow(SQLModel, table=True):
    """撥款傳票拆出的手續費進項稅額，等平台的發票連結（`input_doc_id`）。"""

    __tablename__ = "acc_fee_input_pending"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    voucher_id: uuid.UUID
    channel_account_id: uuid.UUID
    vat_period: str
    net: int = Field(sa_type=BigInteger)
    tax: int = Field(sa_type=BigInteger)
    input_doc_id: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class PayoutBankClearRow(SQLModel, table=True):
    """銀行明細確認「平台撥款」建議時沖的撥款資料（明細仍對上 `voucher_id` 才算數）。"""

    __tablename__ = "acc_payout_bank_clear"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    statement_id: uuid.UUID
    bank_line_id: uuid.UUID
    voucher_id: uuid.UUID
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
