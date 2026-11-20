"""個資保護的資料列（migration 000513）。"""

import uuid
from datetime import date, datetime

from sqlalchemy import ARRAY, BigInteger, Column, Date, DateTime, LargeBinary, Text
from sqlmodel import Field, SQLModel


def _tz(nullable: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=nullable)


class PrivacyRequestRow(SQLModel, table=True):
    """當事人的個資請求；只存查找鍵的種類與 HMAC，不存原文。"""

    __tablename__ = "privacy_request"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    company_id: uuid.UUID
    kind: str
    received_on: date = Field(sa_column=Column(Date, nullable=False))
    verification_note: str
    due_on: date = Field(sa_column=Column(Date, nullable=False))
    status: str = "open"
    result_note: str | None = None
    subject_key_kind: str
    subject_key_hash: str
    created_by: uuid.UUID | None = None
    created_at: datetime = Field(sa_column=_tz())
    closed_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    row_version: int = 1


class PiiRestrictionRow(SQLModel, table=True):
    """停止利用：帳務單據依法保留、但限制顯示的目標。"""

    __tablename__ = "pii_restriction"

    company_id: uuid.UUID = Field(primary_key=True)
    target_table: str = Field(primary_key=True)
    target_id: str = Field(primary_key=True)
    request_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    created_at: datetime = Field(sa_column=_tz())


class PiiRetentionRow(SQLModel, table=True):
    """保存期滿要清除的個資欄位與 JSON 鍵。"""

    __tablename__ = "pii_retention"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    company_id: uuid.UUID
    target_table: str
    target_id: str
    columns: list[str] = Field(default_factory=list, sa_column=Column(ARRAY(Text), nullable=False))
    json_keys: list[str] = Field(
        default_factory=list, sa_column=Column(ARRAY(Text), nullable=False)
    )
    record_class: str
    clear_after: date = Field(sa_column=Column(Date, nullable=False))
    cleared_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    request_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))


class PrivacyExportRow(SQLModel, table=True):
    """匯出給當事人的檔案（24 小時內以下載代碼取用，只存代碼的雜湊）。"""

    __tablename__ = "privacy_export"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    request_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    token_hash: str
    file_data: bytes | None = Field(default=None, sa_column=Column(LargeBinary, nullable=True))
    row_count: int
    created_by: uuid.UUID | None = None
    created_at: datetime = Field(sa_column=_tz())
    expires_at: datetime = Field(sa_column=_tz())
