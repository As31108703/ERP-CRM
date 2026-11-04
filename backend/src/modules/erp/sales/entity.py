"""銷售單據的資料列（子專案 2 §5.8）：報價單、訂單（含明細）與訂金。

明細共同欄位見 `SalesLine`：`line_kind`（`item|adjustment`）、`item_id`（調整列為 NULL）、
`description`、`qty`、`unit_price_minor`、`discount_pct`、`discount_minor`（明細折扣金額，分）、
`tax_type`、`bundle_snapshot`
（組合商品才有）、`warehouse_id`、`applied_rule_id`、`applied_rule_label`、`rule_removed`
（使用者以 `remove_rule: true` 移除價格規則）與 `source_line_id`。
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, Column, Numeric
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.docs import DocHeader, DocLine
from src.modules.erp.common.master import tz


def _qty(default: Decimal | None = Decimal(0)) -> Any:
    return Field(default=default, sa_type=Numeric(18, 4))  # type: ignore[call-overload]


def _money(default: int | None = 0) -> Any:
    return Field(default=default, sa_type=BigInteger)  # type: ignore[call-overload]


def _json() -> Any:
    return Field(default=None, sa_type=JSONB)  # type: ignore[call-overload]


class SalesLine(DocLine):
    line_kind: str = "item"
    item_id: uuid.UUID | None = None
    description: str | None = None
    qty: Decimal = _qty()
    unit_price_minor: int = _money()
    discount_pct: Decimal | None = Field(default=None, sa_type=Numeric(7, 4))  # type: ignore[call-overload]
    discount_minor: int = _money()
    tax_type: str = "taxable"
    bundle_snapshot: list[dict[str, Any]] | None = _json()
    warehouse_id: uuid.UUID | None = None
    applied_rule_id: uuid.UUID | None = None
    applied_rule_label: str | None = None
    rule_removed: bool = False


# --- 報價單 ------------------------------------------------------------------------------


class QuoteRow(DocHeader, table=True):
    __tablename__ = "sal_quote"

    customer_id: uuid.UUID
    deal_id: uuid.UUID | None = None
    valid_until: date | None = None
    payment_terms: str = "cash"
    price_includes_tax: bool = True
    order_discount: int = _money()
    series_id: uuid.UUID
    revision: int = 1
    order_id: uuid.UUID | None = None


class QuoteLineRow(SalesLine, table=True):
    __tablename__ = "sal_quote_line"


# --- 訂單 --------------------------------------------------------------------------------


class SalesOrderRow(DocHeader, table=True):
    __tablename__ = "sal_order"

    customer_id: uuid.UUID | None = None
    warehouse_id: uuid.UUID
    delivery_date: date | None = None
    price_includes_tax: bool = True
    payment_terms: str = "cash"
    order_discount: int = _money()
    channel_account_id: uuid.UUID | None = None
    channel_order_no: str | None = None
    buyer: dict[str, Any] | None = _json()
    invoice_by: str = "merchant"
    buyer_tax_id: str | None = None
    invoice_title: str | None = None
    carrier_type: str | None = None
    carrier_id_enc: str | None = None
    npoban: str | None = None
    want_paper: bool = False
    payment_status: str = "unpaid"
    paid_at: datetime | None = tz(nullable=True)
    payment_note: str | None = None
    shortages: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSONB, nullable=False, server_default="[]"),
    )


class SalesOrderLineRow(SalesLine, table=True):
    __tablename__ = "sal_order_line"

    shipped_qty: Decimal = _qty()


# --- 訂金 --------------------------------------------------------------------------------


class DepositRow(SQLModel, table=True):
    __tablename__ = "sal_deposit"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    order_id: uuid.UUID
    tax_type: str
    net: int = _money()
    tax: int = _money()
    total: int = _money()
    request_id: int = Field(sa_type=BigInteger)  # type: ignore[call-overload]
    invoice_no: str | None = None
    invoice_date: date | None = None
    applied_net: int = _money()
    applied_tax: int = _money()
    status: str = "requested"
    created_at: datetime = tz(nullable=False)
