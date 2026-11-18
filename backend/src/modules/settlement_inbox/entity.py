"""撥款報表進件的資料表（migration 000409）：`settlement_import` 一次匯入一列（檔案匯入框架的
批次加上通路帳號與確認結果）。撥款明細在子專案 3 的 `acc_payout_statement`／`acc_payout_line`，
本模組不存明細、沒有「已對帳」欄位。"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Column, DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel


class SettlementImportRow(SQLModel, table=True):
    __tablename__ = "settlement_import"

    batch_id: uuid.UUID = Field(primary_key=True)
    workspace_id: uuid.UUID
    channel_account_id: uuid.UUID
    # [{statement_key, status, statement_id, mismatched_lines}]
    results: list[dict[str, Any]] = Field(sa_column=Column(JSONB, nullable=False))
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
