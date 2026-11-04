"""出貨單、銷貨退回單的資料列（子專案 2 §5.8）。

- `ShipmentRow`／`ShipmentLineRow`（`sal_shipment`／`_line`）：明細欄位與訂單明細相同（見
  `entity.SalesLine`，但沒有價格規則欄位），另有指定的批號（`lot_id`、`lot_no`）與過帳時存下的
  金額：`amount_minor`（依單據含稅與否的小計，分）、`net_minor`（未稅，分）、`net_amount`、
  `tax_amount`（元）；
- `ShipmentDepositRow`（`sal_shipment_deposit`）：出貨扣抵的訂金，作廢時 `reversed`；
- `ReturnRow`／`ReturnLineRow`（`sal_return`／`_line`）：`qty = 0` 是純折讓列，折讓金額
  `allowance_minor`（分）；過帳時存下退貨與折讓的金額。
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


def _qty() -> Any:
    return Field(default=Decimal(0), sa_type=Numeric(18, 4))  # type: ignore[call-overload]


def _money(default: int | None = 0) -> Any:
    return Field(default=default, sa_type=BigInteger)  # type: ignore[call-overload]


class ShipmentRow(DocHeader, table=True):
    __tablename__ = "sal_shipment"

    customer_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    warehouse_id: uuid.UUID
    price_includes_tax: bool = True
    payment_terms: str = "cash"
    invoice_by: str = "merchant"
    carrier: str | None = None
    tracking_no: str | None = None
    invoice_no: str | None = None
    invoice_date: date | None = None
    invoice_voided_at: datetime | None = tz(nullable=True)
    deposit_net_applied: int = _money()
    deposit_tax_applied: int = _money()
    sale_request_id: int | None = _money(None)


class ShipmentLineRow(DocLine, table=True):
    __tablename__ = "sal_shipment_line"

    line_kind: str = "item"
    item_id: uuid.UUID | None = None
    description: str | None = None
    qty: Decimal = _qty()
    unit_price_minor: int = _money()
    discount_pct: Decimal | None = Field(default=None, sa_type=Numeric(7, 4))  # type: ignore[call-overload]
    discount_minor: int = _money()
    tax_type: str = "taxable"
    bundle_snapshot: list[dict[str, Any]] | None = Field(default=None, sa_type=JSONB)  # type: ignore[call-overload]
    warehouse_id: uuid.UUID | None = None
    lot_id: uuid.UUID | None = None
    lot_no: str | None = None
    amount_minor: int | None = _money(None)
    net_minor: int | None = _money(None)
    net_amount: int | None = _money(None)
    tax_amount: int | None = _money(None)


class ShipmentDepositRow(SQLModel, table=True):
    __tablename__ = "sal_shipment_deposit"

    workspace_id: uuid.UUID = Field(primary_key=True)
    shipment_id: uuid.UUID = Field(primary_key=True)
    deposit_id: uuid.UUID = Field(primary_key=True)
    request_id: int = Field(sa_type=BigInteger)  # type: ignore[call-overload]
    net: int = _money()
    tax: int = _money()
    reversed: bool = False
    created_at: datetime = tz(nullable=False)


class ReturnRow(DocHeader, table=True):
    __tablename__ = "sal_return"

    shipment_id: uuid.UUID
    disposition: str = "restock"
    adjustment_request_id: int | None = _money(None)
    adjustment_result: str | None = None
    adjustment_no: str | None = None
    adjustment_date: date | None = None
    deposit_applied: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSONB, nullable=False, server_default="[]"),
    )


class ReturnLineRow(DocLine, table=True):
    __tablename__ = "sal_return_line"

    shipment_line_id: uuid.UUID
    line_kind: str = "item"
    item_id: uuid.UUID | None = None
    qty: Decimal = _qty()
    allowance_minor: int = _money()
    tax_type: str = "taxable"
    warehouse_id: uuid.UUID | None = None
    lot_id: uuid.UUID | None = None
    amount_minor: int | None = _money(None)
    net_minor: int | None = _money(None)
    net_amount: int | None = _money(None)
    tax_amount: int | None = _money(None)
    allowance_net: int | None = _money(None)
    allowance_tax: int | None = _money(None)
