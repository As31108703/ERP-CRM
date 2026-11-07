"""製造的資料列（子專案 2 §5.9）。BOM 不是單據（沒有單號），以主件與版本號識別。"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, FetchedValue, Numeric
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz


class MfgBomRow(SQLModel, table=True):
    """BOM 表頭：同一主件可以有多個版本，同時最多一個 `active`（部分唯一索引）。"""

    __tablename__ = "mfg_bom"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    item_id: uuid.UUID
    version: int
    base_qty: Decimal = Field(sa_type=Numeric(18, 4))  # type: ignore[call-overload]
    status: str
    notes: str | None = None
    activated_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_by: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    seq: int | None = Field(
        default=None,
        sa_type=BigInteger,  # type: ignore[call-overload]
        sa_column_kwargs={"server_default": FetchedValue(), "nullable": False},
    )


class MfgBomLineRow(SQLModel, table=True):
    """BOM 明細：每 `base_qty` 個主件用 `qty` 個元件（庫存單位），另加損耗率 `scrap_pct`（%）。"""

    __tablename__ = "mfg_bom_line"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    bom_id: uuid.UUID
    line_no: int
    component_item_id: uuid.UUID
    qty: Decimal = Field(sa_type=Numeric(18, 4))  # type: ignore[call-overload]
    scrap_pct: Decimal = Field(default=Decimal(0), sa_type=Numeric(5, 2))  # type: ignore[call-overload]
    backflush: bool = True
    notes: str | None = None
