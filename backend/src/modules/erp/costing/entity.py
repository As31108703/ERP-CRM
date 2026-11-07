"""成本結算的資料列（子專案 2 §5.6）。`cst_item_cost`、`cst_wo_cost` 由結算以整批 INSERT 寫入，
這裡只供讀取。"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, Column, DateTime, Numeric
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.platform import audit


class CostPeriodRow(SQLModel, table=True):
    __tablename__ = "cst_period"

    workspace_id: uuid.UUID = Field(primary_key=True)
    yyyymm: str = Field(primary_key=True)
    status: str
    closed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    closed_by: uuid.UUID | None = None
    close_event_id: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    # 製造：結算時輸入的人工、製造費用（分）與分攤基礎（`hours`／`material`）；重新開啟時清空
    labor_minor: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    overhead_minor: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    allocation_basis: str | None = None
    row_version: int = 1
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


def _qty() -> Any:
    return Field(sa_type=Numeric(18, 4))  # type: ignore[call-overload]


def _cents() -> Any:
    return Field(sa_type=BigInteger)  # type: ignore[call-overload]


class ItemCostRow(SQLModel, table=True):
    __tablename__ = "cst_item_cost"

    workspace_id: uuid.UUID = Field(primary_key=True)
    yyyymm: str = Field(primary_key=True)
    item_id: uuid.UUID = Field(primary_key=True)
    open_qty: Decimal = _qty()
    open_value: int = _cents()
    in_valued_qty: Decimal = _qty()
    in_valued_value: int = _cents()
    in_avg_qty: Decimal = _qty()
    in_avg_value: int = _cents()
    sources: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    avg_unit_cost: Decimal = Field(sa_type=Numeric(30, 10))  # type: ignore[call-overload]
    out_qty: Decimal = _qty()
    out_value: int = _cents()
    end_qty: Decimal = _qty()
    end_value: int = _cents()


class WoCostRow(SQLModel, table=True):
    """每月每張工單的成本（在製品明細帳的來源），四欄金額都是分。"""

    __tablename__ = "cst_wo_cost"

    workspace_id: uuid.UUID = Field(primary_key=True)
    yyyymm: str = Field(primary_key=True)
    work_order_id: uuid.UUID = Field(primary_key=True)
    open_material: int = _cents()
    open_labor: int = _cents()
    open_overhead: int = _cents()
    open_subcontract: int = _cents()
    in_material: int = _cents()
    in_labor: int = _cents()
    in_overhead: int = _cents()
    in_subcontract: int = _cents()
    out_material: int = _cents()
    out_labor: int = _cents()
    out_overhead: int = _cents()
    out_subcontract: int = _cents()
    loss_minor: int = _cents()
    end_material: int = _cents()
    end_labor: int = _cents()
    end_overhead: int = _cents()
    end_subcontract: int = _cents()
    fg_qty: Decimal = _qty()
    hours: Decimal = Field(sa_type=Numeric(12, 2))  # type: ignore[call-overload]


# 結算與重新開啟以 audit.note 指定變動（月份）；這裡登記讓一般的欄位追蹤也記得狀態
audit.register_table(CostPeriodRow.__tablename__, ("yyyymm", "status"))
audit.register_table(ItemCostRow.__tablename__, ("yyyymm", "item_id", "end_qty", "end_value"))
audit.register_table(WoCostRow.__tablename__, ("yyyymm", "work_order_id", "loss_minor"))
audit.register_target("cost", "成本月份")
