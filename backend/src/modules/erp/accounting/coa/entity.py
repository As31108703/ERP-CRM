"""科目表的資料列：科目（`acc_account`）、系統角色所在（`acc_account_role`）與銀行帳戶
（`acc_bank_account`）。科目的身分是 `id`；代碼是公司的科目屬性，歷史傳票指向 id。"""

import uuid
from datetime import date, datetime

from sqlalchemy import Column, Date, SmallInteger
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz


class AccountRow(SQLModel, table=True):
    __tablename__ = "acc_account"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    code: str
    name: str
    parent_id: uuid.UUID | None = None
    level: int = Field(sa_column=Column(SmallInteger, nullable=False))
    category: str
    normal_side: str
    postable: bool = True
    cost_class: str | None = None
    requires_party: bool = False
    template_code: str | None = None
    explanation: str | None = None
    channel_account_id: uuid.UUID | None = None
    archived_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class AccountRoleRow(SQLModel, table=True):
    """一個角色同一時間只在一個科目上（主鍵 `(company_id, role)`）。"""

    __tablename__ = "acc_account_role"

    company_id: uuid.UUID = Field(primary_key=True)
    role: str = Field(primary_key=True)
    account_id: uuid.UUID
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class AccBankAccountRow(SQLModel, table=True):
    __tablename__ = "acc_bank_account"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    bank_code: str
    branch_code: str | None = None
    account_no: str
    display_name: str
    account_id: uuid.UUID
    opening_date: date | None = Field(default=None, sa_column=Column(Date, nullable=True))
    archived_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
