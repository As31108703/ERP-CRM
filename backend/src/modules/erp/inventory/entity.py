"""庫存主檔的資料列（子專案 2 §5.3）。`inv_balance` 本 Task 只建表，由庫存異動（Task 7）寫入。"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, FetchedValue, Numeric
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz


def _qty() -> object:
    return Field(default=Decimal(0), sa_type=Numeric(18, 4))  # type: ignore[call-overload]


class ItemRow(SQLModel, table=True):
    __tablename__ = "inv_item"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    code: str
    code_key: str
    barcode: str | None = None
    name: str
    spec: str | None = None
    category: str | None = None
    item_type: str
    replenish: str | None = None
    stock_unit: str
    purchase_unit: str
    purchase_factor: int = 1
    allow_fraction: bool = False
    tax_type: str
    sale_price_minor: int = Field(default=0, sa_type=BigInteger)  # type: ignore[call-overload]
    wholesale_price_minor: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    purchase_price_minor: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    lot_tracked: bool = False
    shelf_life_days: int | None = None
    safety_stock: Decimal = _qty()  # type: ignore[assignment]
    reorder_point: Decimal = _qty()  # type: ignore[assignment]
    lead_time_days: int = 0
    min_order_qty: Decimal = _qty()  # type: ignore[assignment]
    order_multiple: Decimal = _qty()  # type: ignore[assignment]
    default_supplier_id: uuid.UUID | None = None
    archived_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    seq: int | None = Field(
        default=None,
        sa_type=BigInteger,  # type: ignore[call-overload]
        sa_column_kwargs={"server_default": FetchedValue(), "nullable": False},
    )


class BundleLineRow(SQLModel, table=True):
    __tablename__ = "inv_bundle_line"

    workspace_id: uuid.UUID = Field(primary_key=True)
    bundle_item_id: uuid.UUID = Field(primary_key=True)
    component_item_id: uuid.UUID = Field(primary_key=True)
    qty: Decimal = Field(sa_type=Numeric(18, 4))  # type: ignore[call-overload]
    seq: int


class WarehouseRow(SQLModel, table=True):
    __tablename__ = "inv_warehouse"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    code: str
    code_key: str
    name: str
    kind: str
    nettable: bool = True
    # 協力廠倉（kind = subcontractor）所屬的委外供應商；其他倉庫為 None
    party_id: uuid.UUID | None = None
    archived_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    seq: int | None = Field(
        default=None,
        sa_type=BigInteger,  # type: ignore[call-overload]
        sa_column_kwargs={"server_default": FetchedValue(), "nullable": False},
    )
