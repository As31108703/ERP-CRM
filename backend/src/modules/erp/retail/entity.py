"""零售的資料列：會員、價格規則、門市銷售單（含明細）、門市銷售的發票與防重複匯入的鍵。"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, Column, FetchedValue, Numeric
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.docs import DocHeader, DocLine
from src.modules.erp.common.master import tz


def _seq() -> Any:
    return Field(
        default=None,
        sa_type=BigInteger,  # type: ignore[call-overload]
        sa_column_kwargs={"server_default": FetchedValue(), "nullable": False},
    )


def _json_list() -> Any:
    return Field(default_factory=list, sa_column=Column(JSONB, nullable=False))


class MemberRow(SQLModel, table=True):
    __tablename__ = "rtl_member"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    member_no: str
    member_no_key: str
    name: str
    phone: str | None = None
    phone_key: str | None = None
    email: str | None = None
    birthday: date | None = None
    joined_on: date
    notes: str | None = None
    archived_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    seq: int | None = _seq()


class PriceRuleRow(SQLModel, table=True):
    __tablename__ = "rtl_price_rule"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    kind: str
    label: str
    item_id: uuid.UUID | None = None
    category: str | None = None
    price_minor: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    price_includes_tax: bool | None = None
    min_qty: Decimal | None = Field(default=None, sa_type=Numeric(18, 4))  # type: ignore[call-overload]
    discount_pct: Decimal | None = Field(default=None, sa_type=Numeric(5, 2))  # type: ignore[call-overload]
    starts_on: date | None = None
    ends_on: date | None = None
    archived_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    seq: int | None = _seq()


class StoreSaleRow(DocHeader, table=True):
    __tablename__ = "rtl_store_sale"

    warehouse_id: uuid.UUID
    batch_id: uuid.UUID | None = None
    invoices_registered: bool = False
    registered_invoice_nos: list[str] = _json_list()
    skipped_invoice_nos: list[str] = _json_list()
    # 略過的發票號碼 → 原因代碼（門市發票登錄處理器給的，例如 `number_taken`）
    skipped_invoice_reasons: dict[str, str] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False)
    )
    payments: dict[str, int] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))


class StoreSaleLineRow(DocLine, table=True):
    __tablename__ = "rtl_store_sale_line"

    row_no: int | None = None
    item_id: uuid.UUID
    qty: Decimal = Field(sa_type=Numeric(18, 4))  # type: ignore[call-overload]
    amount: int = Field(sa_type=BigInteger)  # type: ignore[call-overload]
    tax_type: str
    invoice_no: str | None = None
    txn_no: str | None = None
    member_id: uuid.UUID | None = None
    payment: str | None = None
    bundle_snapshot: list[dict[str, Any]] | None = Field(default=None, sa_type=JSONB)  # type: ignore[call-overload]


class StoreSaleInvoiceRow(SQLModel, table=True):
    __tablename__ = "rtl_store_sale_invoice"

    workspace_id: uuid.UUID = Field(primary_key=True)
    store_sale_id: uuid.UUID = Field(primary_key=True)
    invoice_no: str = Field(primary_key=True)
    invoice_date: date
    tax_type: str
    total: int = Field(sa_type=BigInteger)  # type: ignore[call-overload]
    buyer_tax_id: str | None = None
    voided: bool = False


class StoreSaleKeyRow(SQLModel, table=True):
    __tablename__ = "rtl_store_sale_key"

    company_id: uuid.UUID = Field(primary_key=True)
    key_kind: str = Field(primary_key=True)
    key: str = Field(primary_key=True)
    store_sale_id: uuid.UUID
