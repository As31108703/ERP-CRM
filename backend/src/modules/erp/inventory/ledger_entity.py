"""庫存帳與庫存單據的資料列（子專案 2 §5.3）。

- `LotRow`（`inv_lot`）：批號，同商品內 `lot_no_key`（NFKC、去頭尾空白、casefold）唯一；
- `MoveRow`（`inv_move`）：庫存異動，只能新增（trigger），寫入一律經 `ledger.post_moves`；
- 期初開帳、調撥、調整、盤點的表頭與明細（共同欄位見 `common.docs`）。
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Column, Numeric
from sqlmodel import Field, SQLModel

from src.modules.erp.common.docs import DocHeader, DocLine
from src.modules.erp.common.master import tz


def _qty(*, nullable: bool = False) -> object:
    return Field(
        default=None if nullable else Decimal(0),
        sa_type=Numeric(18, 4),  # type: ignore[call-overload]
        sa_column_kwargs={"nullable": nullable},
    )


class LotRow(SQLModel, table=True):
    __tablename__ = "inv_lot"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    item_id: uuid.UUID
    lot_no: str
    lot_no_key: str
    expiry_date: date | None = None
    received_on: date
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class MoveRow(SQLModel, table=True):
    __tablename__ = "inv_move"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    workspace_id: uuid.UUID
    item_id: uuid.UUID
    warehouse_id: uuid.UUID
    lot_id: uuid.UUID | None = None
    qty: Decimal = _qty()  # type: ignore[assignment]
    doc_date: date
    doc_kind: str
    doc_id: uuid.UUID
    doc_line_id: uuid.UUID | None = None
    move_kind: str
    reason: str | None = None
    bundle_item_id: uuid.UUID | None = None
    reverses_move_id: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    inflow_value_minor: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    cost_minor: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


# --- 期初開帳 ---------------------------------------------------------------------------


class OpeningRow(DocHeader, table=True):
    __tablename__ = "inv_opening"


class OpeningLineRow(DocLine, table=True):
    __tablename__ = "inv_opening_line"

    item_id: uuid.UUID
    warehouse_id: uuid.UUID
    qty: Decimal = _qty()  # type: ignore[assignment]
    unit_cost_minor: int = Field(default=0, sa_type=BigInteger)  # type: ignore[call-overload]
    lot_no: str | None = None
    expiry_date: date | None = None


# --- 調撥 -------------------------------------------------------------------------------


class TransferRow(DocHeader, table=True):
    __tablename__ = "inv_transfer"

    from_warehouse_id: uuid.UUID
    to_warehouse_id: uuid.UUID


class TransferLineRow(DocLine, table=True):
    __tablename__ = "inv_transfer_line"

    item_id: uuid.UUID
    qty: Decimal = _qty()  # type: ignore[assignment]
    lot_id: uuid.UUID | None = None


# --- 調整 -------------------------------------------------------------------------------


class AdjustRow(DocHeader, table=True):
    __tablename__ = "inv_adjust"

    warehouse_id: uuid.UUID | None = None
    reason: str


class AdjustLineRow(DocLine, table=True):
    __tablename__ = "inv_adjust_line"

    item_id: uuid.UUID
    warehouse_id: uuid.UUID
    direction: str
    qty: Decimal = _qty()  # type: ignore[assignment]
    lot_id: uuid.UUID | None = None
    lot_no: str | None = None
    expiry_date: date | None = None


# --- 盤點 -------------------------------------------------------------------------------


class CountRow(DocHeader, table=True):
    __tablename__ = "inv_count"

    warehouse_id: uuid.UUID
    category: str | None = None
    snapshot_move_id: int = Field(default=0, sa_type=BigInteger)  # type: ignore[call-overload]


class CountLineRow(DocLine, table=True):
    __tablename__ = "inv_count_line"

    item_id: uuid.UUID
    lot_id: uuid.UUID | None = None
    snapshot_qty: Decimal = _qty()  # type: ignore[assignment]
    counted_qty: Decimal | None = _qty(nullable=True)  # type: ignore[assignment]
