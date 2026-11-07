"""工單、工單用料、領料、退料與完工入庫單的資料列（子專案 2 §5.9；共同欄位見 `common.docs`）。"""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import BigInteger, Numeric
from sqlmodel import Field, SQLModel

from src.modules.erp.common.docs import DocHeader, DocLine


def _qty(default: Decimal | None = Decimal(0)) -> object:
    return Field(default=default, sa_type=Numeric(18, 4))  # type: ignore[call-overload]


class WorkOrderRow(DocHeader, table=True):
    __tablename__ = "mfg_work_order"

    item_id: uuid.UUID
    bom_id: uuid.UUID | None = None
    planned_qty: Decimal = _qty()  # type: ignore[assignment]
    completed_qty: Decimal = _qty()  # type: ignore[assignment]
    planned_start: date | None = None
    planned_end: date | None = None
    issue_warehouse_id: uuid.UUID
    fg_warehouse_id: uuid.UUID
    subcontract: bool = False
    supplier_id: uuid.UUID | None = None
    subcontract_unit_price_minor: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    completed_on: date | None = None
    closed_on: date | None = None
    complete_reason: str | None = None


class WoMaterialRow(SQLModel, table=True):
    """工單用料（建立時的快照）；`issued_qty`、`returned_qty`、`sent_qty` 只在過帳與作廢時更新。"""

    __tablename__ = "mfg_wo_material"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    work_order_id: uuid.UUID
    line_no: int
    item_id: uuid.UUID
    line_qty: Decimal = _qty()  # type: ignore[assignment]
    base_qty: Decimal = _qty(Decimal(1))  # type: ignore[assignment]
    scrap_pct: Decimal = Field(default=Decimal(0), sa_type=Numeric(5, 2))  # type: ignore[call-overload]
    backflush: bool = True
    required_qty: Decimal = _qty()  # type: ignore[assignment]
    issued_qty: Decimal = _qty()  # type: ignore[assignment]
    returned_qty: Decimal = _qty()  # type: ignore[assignment]
    sent_qty: Decimal = _qty()  # type: ignore[assignment]
    notes: str | None = None


class IssueRow(DocHeader, table=True):
    __tablename__ = "mfg_issue"

    work_order_id: uuid.UUID
    warehouse_id: uuid.UUID
    over_issue_reason: str | None = None


class IssueLineRow(DocLine, table=True):
    __tablename__ = "mfg_issue_line"

    wo_material_id: uuid.UUID
    item_id: uuid.UUID
    qty: Decimal = _qty()  # type: ignore[assignment]
    lot_id: uuid.UUID | None = None


class MaterialReturnRow(DocHeader, table=True):
    __tablename__ = "mfg_material_return"

    work_order_id: uuid.UUID
    warehouse_id: uuid.UUID


class MaterialReturnLineRow(DocLine, table=True):
    __tablename__ = "mfg_material_return_line"

    wo_material_id: uuid.UUID
    item_id: uuid.UUID
    qty: Decimal = _qty()  # type: ignore[assignment]
    lot_no: str | None = None
    lot_id: uuid.UUID | None = None


class FgReceiptRow(DocHeader, table=True):
    """完工入庫單：一張只入一個工單的主件（沒有明細表）；委外欄位的金額是「元」。"""

    __tablename__ = "mfg_fg_receipt"

    work_order_id: uuid.UUID
    qty: Decimal = _qty()  # type: ignore[assignment]
    labor_hours: Decimal | None = Field(default=None, sa_type=Numeric(10, 2))  # type: ignore[call-overload]
    warehouse_id: uuid.UUID
    lot_no: str | None = None
    expiry_date: date | None = None
    lot_id: uuid.UUID | None = None
    fee_net: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    fee_tax_type: str | None = None
    fee_tax: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    fee_total: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    supplier_invoice_no: str | None = None
    supplier_invoice_date: date | None = None
