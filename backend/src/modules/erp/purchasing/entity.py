"""採購單據的資料列（子專案 2 §5.5，共同欄位見 `common.docs`）。

明細共同欄位（`PurLine`）：`qty` 是輸入單位的數量、`unit` 是輸入單位（`stock`｜`purchase`）、
`stock_qty` 是換算後的庫存數量、`unit_price_minor` 是每輸入單位的單價
（依表頭 `price_includes_tax`）。
"""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import BigInteger, Numeric
from sqlmodel import Field, SQLModel

from src.modules.erp.common.docs import DocHeader, DocLine


def _qty(default: Decimal | None = Decimal(0)) -> object:
    return Field(default=default, sa_type=Numeric(18, 4))  # type: ignore[call-overload]


def _money(default: int | None = 0) -> object:
    return Field(default=default, sa_type=BigInteger)  # type: ignore[call-overload]


class PurHeader(SQLModel):
    supplier_id: uuid.UUID
    price_includes_tax: bool = False


class PurLine(SQLModel):
    item_id: uuid.UUID
    description: str | None = None
    qty: Decimal = _qty()  # type: ignore[assignment]
    unit: str = "stock"
    stock_qty: Decimal = _qty()  # type: ignore[assignment]
    unit_price_minor: int = _money()  # type: ignore[assignment]
    discount_pct: Decimal | None = Field(default=None, sa_type=Numeric(7, 4))  # type: ignore[call-overload]
    tax_type: str = "taxable"
    warehouse_id: uuid.UUID | None = None
    lot_no: str | None = None
    expiry_date: date | None = None


# --- 採購單 -----------------------------------------------------------------------------


class OrderRow(DocHeader, PurHeader, table=True):
    __tablename__ = "pur_order"

    order_discount: int = _money()  # type: ignore[assignment]
    warehouse_id: uuid.UUID | None = None


class OrderLineRow(DocLine, PurLine, table=True):
    __tablename__ = "pur_order_line"

    expected_date: date | None = None
    received_qty: Decimal = _qty()  # type: ignore[assignment]


# --- 進貨單 -----------------------------------------------------------------------------


class ReceiptRow(DocHeader, PurHeader, table=True):
    __tablename__ = "pur_receipt"

    order_discount: int = _money()  # type: ignore[assignment]
    warehouse_id: uuid.UUID | None = None
    supplier_invoice_no: str | None = None
    supplier_invoice_date: date | None = None


class ReceiptLineRow(DocLine, PurLine, table=True):
    __tablename__ = "pur_receipt_line"

    lot_id: uuid.UUID | None = None
    net_minor: int | None = _money(None)  # type: ignore[assignment]


# --- 進貨退出單 -------------------------------------------------------------------------


class ReturnRow(DocHeader, PurHeader, table=True):
    __tablename__ = "pur_return"

    receipt_id: uuid.UUID


class ReturnLineRow(DocLine, PurLine, table=True):
    __tablename__ = "pur_return_line"

    receipt_line_id: uuid.UUID
    lot_id: uuid.UUID | None = None
    net_minor: int | None = _money(None)  # type: ignore[assignment]
    net_amount: int | None = _money(None)  # type: ignore[assignment]
    tax_amount: int | None = _money(None)  # type: ignore[assignment]
