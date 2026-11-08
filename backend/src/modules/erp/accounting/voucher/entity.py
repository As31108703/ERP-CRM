"""傳票核心的資料列（migration `20261104000203_acc_vouchers.sql`）。"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, Column, Date, FetchedValue
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz


def _seq() -> Column:  # type: ignore[type-arg]
    # 資料庫產生（identity）：寫入時不帶值，保留建立順序
    return Column(BigInteger, server_default=FetchedValue(), nullable=False)


class AccPeriodRow(SQLModel, table=True):
    """總帳期間（`yyyymm` 或決算調整期 `yyyy13`）。沒有資料列的期間視為未鎖定。"""

    __tablename__ = "acc_period"

    company_id: uuid.UUID = Field(primary_key=True)
    period: str = Field(primary_key=True)
    status: str = "open"
    locked_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    locked_by: uuid.UUID | None = None
    # 鎖定當下的身分白話，例如「記帳士 王小明」
    locked_by_label: str | None = None
    # 鎖定者當下的角色（bookkeeper 時請使用者聯絡記帳士，其他聯絡老闆）
    locked_by_role: str | None = None
    reopen_count: int = 0
    # 鎖定時仍然存在的提醒（以「；」連接），重新開啟時清空（Task 13）
    close_note: str | None = None
    row_version: int = 1
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class VoucherRow(SQLModel, table=True):
    __tablename__ = "acc_voucher"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    seq: int | None = Field(default=None, sa_column=_seq())
    doc_no: str | None = None
    voucher_date: date = Field(sa_column=Column(Date, nullable=False))
    period: str
    kind: str
    display_type: str
    status: str = "draft"
    review_status: str = "pending"
    summary: str
    source_kind: str
    source_id: str
    source_seq: int = 1
    source_doc_kind: str | None = None
    source_doc_id: uuid.UUID | None = None
    source_doc_no: str | None = None
    source_event_type: str | None = None
    reverses_voucher_id: uuid.UUID | None = None
    reversed_by_voucher_id: uuid.UUID | None = None
    correction_of_voucher_id: uuid.UUID | None = None
    reason: str | None = None
    prepared_by_kind: str
    prepared_by_account_id: uuid.UUID | None = None
    on_behalf_of_account_id: uuid.UUID | None = None
    original_actor_account_id: uuid.UUID | None = None
    posted_by: uuid.UUID | None = None
    posted_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    reviewed_by: uuid.UUID | None = None
    reviewed_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    reviewer_firm_id: uuid.UUID | None = None
    voided_by: uuid.UUID | None = None
    voided_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    # 提醒的代碼（輸出時轉成 `[{code, label}]`）
    warnings: list[Any] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class VoucherLineRow(SQLModel, table=True):
    __tablename__ = "acc_voucher_line"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    voucher_id: uuid.UUID
    seq: int
    account_id: uuid.UUID
    debit: int = Field(default=0, sa_type=BigInteger)
    credit: int = Field(default=0, sa_type=BigInteger)
    party_kind: str | None = None
    party_id: uuid.UUID | None = None
    memo: str | None = None
    invoice_no: str | None = None
    due_date: date | None = Field(default=None, sa_column=Column(Date, nullable=True))
    channel_order_no: str | None = None
    open_item_id: uuid.UUID | None = None


class OpenItemRow(SQLModel, table=True):
    __tablename__ = "acc_open_item"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    account_id: uuid.UUID
    side: str
    dc: str
    party_kind: str | None = None
    party_id: uuid.UUID | None = None
    origin_voucher_line_id: uuid.UUID | None = None
    doc_kind: str | None = None
    doc_id: uuid.UUID | None = None
    doc_no: str | None = None
    invoice_no: str | None = None
    channel_order_no: str | None = None
    doc_date: date = Field(sa_column=Column(Date, nullable=False))
    due_date: date | None = Field(default=None, sa_column=Column(Date, nullable=True))
    amount: int = Field(sa_type=BigInteger)
    settled_amount: int = Field(default=0, sa_type=BigInteger)
    original_amount: int = Field(sa_type=BigInteger)
    status: str = "open"
    note: str | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]

    @property
    def open_amount(self) -> int:
        return self.amount - self.settled_amount


class ItemMatchRow(SQLModel, table=True):
    __tablename__ = "acc_item_match"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    company_id: uuid.UUID
    debit_item_id: uuid.UUID
    credit_item_id: uuid.UUID
    amount: int = Field(sa_type=BigInteger)
    source_kind: str
    source_id: str
    matched_on: date = Field(sa_column=Column(Date, nullable=False))
    # 沖帳記在哪個總帳期間（沖帳日的月份；沖回決算調整期的傳票時是 yyyy13）
    period: str
    voided_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
