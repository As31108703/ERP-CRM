"""期初餘額草稿的資料列（migration `20261104000204_acc_opening.sql`）。"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Column
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz


class OpeningDraftRow(SQLModel, table=True):
    __tablename__ = "acc_opening_draft"

    company_id: uuid.UUID = Field(primary_key=True)
    # [{account_id, debit, credit}]（整數元）
    lines: list[Any] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    row_version: int = 1
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
