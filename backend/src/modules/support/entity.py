"""支援授權與支援工作階段的資料列（migration `20261104000508_support.sql`）。"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Column, DateTime
from sqlmodel import Field, SQLModel

# 支援授權的時長（小時）：產品規則，畫面的選項與命令的檢查共用
HOURS_OPTIONS = (1, 24, 72)
SCOPE_READ = "read"

ACTIVE = "active"
EXPIRED = "expired"
REVOKED = "revoked"


def parse_grant_id(raw: object) -> int | None:
    """授權 id（1–18 位 ASCII 數字）；格式不符時 None。"""
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        return None
    return int(raw)


def _tz(nullable: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=nullable)


class SupportGrantRow(SQLModel, table=True):
    __tablename__ = "support_grant"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    company_id: uuid.UUID
    created_by: uuid.UUID
    scope: str = SCOPE_READ
    operator_id: uuid.UUID | None = None
    starts_at: datetime = Field(sa_column=_tz())
    expires_at: datetime = Field(sa_column=_tz())
    revoked_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    revoked_by: uuid.UUID | None = None

    def status(self, now: datetime) -> str:
        if self.revoked_at is not None:
            return REVOKED
        if now >= self.expires_at:
            return EXPIRED
        return ACTIVE

    def live(self, now: datetime) -> bool:
        """未撤銷、`starts_at <= now < expires_at`。"""
        return self.revoked_at is None and self.starts_at <= now < self.expires_at

    @property
    def hours(self) -> int:
        return round((self.expires_at - self.starts_at).total_seconds() / 3600)


class SupportSessionRow(SQLModel, table=True):
    __tablename__ = "support_session"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    grant_id: int = Field(sa_column=Column(BigInteger, nullable=False))
    operator_id: uuid.UUID
    platform_session_id: uuid.UUID
    entry_hash: str | None = None
    entry_expires_at: datetime = Field(sa_column=_tz())
    session_hash: str | None = None
    started_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    last_seen_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    expires_at: datetime = Field(sa_column=_tz())
    rate_start: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    rate_count: int = 0
    created_at: datetime = Field(sa_column=_tz())
