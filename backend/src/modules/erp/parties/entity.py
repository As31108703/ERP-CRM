"""客戶與供應商共用的交易資料與銀行帳戶（`party_id` 指向 `crm_record`，一對一）。"""

import uuid
from datetime import datetime

from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz


class ProfileRow(SQLModel, table=True):
    __tablename__ = "party_trade_profile"

    company_id: uuid.UUID = Field(primary_key=True)
    party_id: uuid.UUID = Field(primary_key=True)
    collection: str
    code: str
    code_key: str
    tax_id: str | None = None
    invoice_title: str | None = None
    billing_address: str | None = None
    shipping_address: str | None = None
    payment_terms: str = "cash"
    terms_days: int = 0
    price_includes_tax: bool = True
    default_warehouse_id: uuid.UUID | None = None
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class BankAccountRow(SQLModel, table=True):
    __tablename__ = "party_bank_account"

    company_id: uuid.UUID = Field(primary_key=True)
    bank_code: str = Field(primary_key=True)
    account_no: str = Field(primary_key=True)
    party_id: uuid.UUID
