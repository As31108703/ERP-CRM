"""自動入帳的資料列（migration `20261104000205_acc_posting.sql`）。"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Column
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz

POSTED = "posted"
SKIPPED = "skipped"
FAILED = "failed"
HANDLED = "handled"
# 處理完畢（不會再入帳）的狀態
DONE = frozenset({POSTED, SKIPPED, HANDLED})
STATUS_LABELS: dict[str, str] = {
    POSTED: "已入帳",
    SKIPPED: "不需要入帳",
    FAILED: "入帳失敗",
    HANDLED: "已處理",
}


class PostingLogRow(SQLModel, table=True):
    __tablename__ = "acc_posting_log"

    company_id: uuid.UUID = Field(primary_key=True)
    event_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    seq: int = Field(sa_column=Column(BigInteger, nullable=False))
    event_type: str
    status: str
    voucher_id: uuid.UUID | None = None
    code: str | None = None
    message: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    attempts: int = 0
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
