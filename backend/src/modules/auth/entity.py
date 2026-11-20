"""帳號相關資料列。"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ARRAY, Column, DateTime, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.core import clock


def _tz(nullable: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=nullable)


def _now() -> datetime:
    # 透過模組屬性呼叫，測試以 monkeypatch 改 clock.utcnow 時一併生效
    return clock.utcnow()


class AccountRow(SQLModel, table=True):
    __tablename__ = "account"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    email: str
    email_key: str
    display_name: str
    password_hash: str
    totp_secret_enc: str | None = None
    totp_enabled: bool = False
    totp_last_step: int | None = None
    backup_code_hashes: list[str] = Field(
        default_factory=list, sa_column=Column(ARRAY(Text), nullable=False)
    )
    # 計算備用碼時金鑰的指紋（`secretbox.key_id`）；NULL 是 000511 之前產生的。金鑰輪換後
    # 統計仍以舊金鑰驗證的帳號
    backup_codes_key_id: str | None = None
    email_verified_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    disabled_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    rate_start: datetime = Field(default_factory=_now, sa_column=_tz())
    rate_count: int = 0
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())


class AuthSessionRow(SQLModel, table=True):
    __tablename__ = "auth_session"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    token_hash: str
    account_id: uuid.UUID
    csrf: str
    active_company_id: uuid.UUID | None = None
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())
    last_seen_at: datetime = Field(default_factory=_now, sa_column=_tz())
    expires_at: datetime = Field(sa_column=_tz())
    ip: str | None = None
    user_agent: str | None = None
    reauth_failures: int = 0


class AuthTokenRow(SQLModel, table=True):
    __tablename__ = "auth_token"

    token_hash: str = Field(primary_key=True)
    purpose: str
    account_id: uuid.UUID | None = None
    email: str | None = None
    password_hash: str | None = None
    display_name: str | None = None
    # 註冊時同意的條款版本（驗證 email 時才寫同意紀錄，見 migration 514）
    legal_accept: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    expires_at: datetime = Field(sa_column=_tz())
    used_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())


class KnownDeviceRow(SQLModel, table=True):
    """曾登入成功的瀏覽器（cookie `erpcrm_device` 的 sha256）。"""

    __tablename__ = "known_device"

    token_hash: str = Field(primary_key=True)
    account_id: uuid.UUID
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())
    expires_at: datetime = Field(sa_column=_tz())
