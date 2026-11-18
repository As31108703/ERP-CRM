"""電子發票的資料列（migration `20261104000302_einvoice_core.sql`）。

資料庫 trigger 保證發票不能改、不能刪（見 migration 的說明）；這裡只描述欄位。
金額是整數「元」，明細單價 `unit_price_minor` 是整數「分」。
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, Column, Numeric, or_
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz

# 設定狀態（細部設計 §5.4）
NOT_CONFIGURED = "not_configured"
TESTING = "testing"
LIVE = "live"
SUSPENDED = "suspended"

PROVIDER_ECPAY = "ecpay"
CARRIER_POLICY_VENDOR = "vendor_member_carrier"
CARRIER_POLICY_PRINT = "print"

# 發票狀態（§5.6）
INVOICE_STATUSES = (
    "draft",
    "queued",
    "issuing",
    "issued",
    "stored",
    "rejected",
    "withdrawn",
    "void_pending",
    "voided",
    "cancel_pending",
    "cancelled",
    "registered",
)
# 還沒送出：可以修改金額、買方、載具、稅別與明細
EDITABLE_STATUSES = frozenset({"draft", "queued", "rejected"})


def _money(*, default: int | None = 0, nullable: bool = False) -> Any:
    return Field(default=default, sa_column=Column(BigInteger, nullable=nullable))


def _qty() -> Any:
    return Field(sa_column=Column(Numeric(18, 4), nullable=False))


class EinvoiceSettingRow(SQLModel, table=True):
    __tablename__ = "einvoice_setting"

    company_id: uuid.UUID = Field(primary_key=True)
    provider: str = PROVIDER_ECPAY
    status: str = NOT_CONFIGURED
    merchant_id_test: str | None = None
    merchant_id_live: str | None = None
    credential_test_id: uuid.UUID | None = None
    credential_live_id: uuid.UUID | None = None
    seller_name: str | None = None
    seller_address: str | None = None
    person_in_charge: str | None = None
    phone: str | None = None
    default_carrier_policy: str = CARRIER_POLICY_VENDOR
    auto_issue: bool = True
    default_zero_tax_reason: str | None = None
    default_customs_clearance_mark: str | None = None
    wizard_acks: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False)
    )
    test_ok_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    live_ok_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    activated_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    activated_by: uuid.UUID | None = None
    suspended_reason: str | None = None
    row_version: int = 1
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


# 字軌的 `provider_status`：最近一次同步時加值中心沒有列出這一段（字軌不能刪除，以狀態標記；
# 畫面與號碼統計都略過）。其他值是轉接器的狀態代碼（`TrackRange.status`）。
TRACK_ABSENT = "absent"
# 現在就能開立的字軌（白名單，修正回合 1 I-1）：加值中心回「使用中」，或沒有狀態（模擬加值中心與
# 舊資料）。大平台已授權但還沒設定（`authorized`）、未啟用、暫停、審核中的都還不能開立。
TRACK_IN_USE = "in_use"


def track_usable(status: str | None) -> bool:
    """這一段字軌現在能不能開立（號碼統計與設定精靈的「字軌」步驟共用）。"""
    return status is None or status == TRACK_IN_USE


def track_usable_clause() -> Any:
    """`track_usable` 的 SQL 條件。"""
    column = EinvoiceTrackRow.provider_status
    return or_(column.is_(None), column == TRACK_IN_USE)  # type: ignore[union-attr]


class EinvoiceTrackRow(SQLModel, table=True):
    __tablename__ = "einvoice_track"

    company_id: uuid.UUID = Field(primary_key=True)
    period: str = Field(primary_key=True)
    track: str = Field(primary_key=True)
    start_no: int = Field(primary_key=True)
    end_no: int
    invoice_type: str = "07"
    provider_status: str | None = None
    used_count: int = 0
    synced_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class EinvoiceRow(SQLModel, table=True):
    __tablename__ = "einvoice"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    origin: str
    provider: str
    purpose: str = "sale"
    request_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    request_kind: str | None = None
    source_kind: str | None = None
    source_id: uuid.UUID | None = None
    source_seq: int = 0
    source_doc_no: str | None = None
    channel_account_id: uuid.UUID | None = None
    channel_order_no: str | None = None
    number: str | None = None
    random_number: str | None = None
    issued_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    period: str | None = None
    kind: str
    exchange_mode: str = "storage"
    buyer_tax_id: str | None = None
    buyer_name: str | None = None
    buyer_email: str | None = None
    buyer_address: str | None = None
    carrier_type: str | None = None
    carrier_id_enc: str | None = None
    donate_npoban: str | None = None
    print_mark: bool = False
    tax_type: str
    zero_tax_reason: str | None = None
    customs_clearance_mark: str | None = None
    sales_amount: int = _money()
    zero_tax_sales_amount: int = _money()
    free_tax_sales_amount: int = _money()
    tax_amount: int = _money()
    total_amount: int = _money()
    taxable_net: int = _money()
    taxable_tax: int = _money()
    remark: str | None = None
    external_kind: str | None = None
    status: str
    held_reason: str | None = None
    store_deadline_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    void_deadline_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    stored_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    needs_query: bool = False
    send_generation: int = 0
    attempts: int = 0
    last_error_code: str | None = None
    last_error_message: str | None = None
    reissued_from_id: uuid.UUID | None = None
    reissued_to_id: uuid.UUID | None = None
    # 開出這張發票的加值中心 API（migration 000308；綠界 `b2c`／`b2b_storage`，模擬加值中心 None）
    issue_api: str | None = None
    # 系統記下開立結果的時間（Task 13 c3；申報後才查到已開出的要提醒）
    recorded_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    store_checked_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    created_by: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    row_version: int = 1


class EinvoiceLineRow(SQLModel, table=True):
    __tablename__ = "einvoice_line"

    invoice_id: uuid.UUID = Field(primary_key=True)
    seq: int = Field(primary_key=True)
    product_id: uuid.UUID | None = None
    description: str
    qty: Decimal = _qty()
    unit_price_minor: int = _money(default=None)
    amount: int = _money(default=None)
    tax_type: str
    remark: str | None = None


class EinvoiceAllowanceRow(SQLModel, table=True):
    __tablename__ = "einvoice_allowance"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    invoice_id: uuid.UUID
    allowance_number: str
    provider_allowance_no: str | None = None
    source_kind: str
    source_id: uuid.UUID | None = None
    request_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    tax_type: str
    amount: int = _money(default=None)
    tax_amount: int = _money(default=None)
    total: int = _money(default=None)
    reason: str | None = None
    issued_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    period: str | None = None
    status: str
    store_deadline_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    stored_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    recorded_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    store_checked_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    needs_query: bool = False
    send_generation: int = 0
    attempts: int = 0
    last_error_code: str | None = None
    last_error_message: str | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    row_version: int = 1


class EinvoiceAllowanceLineRow(SQLModel, table=True):
    __tablename__ = "einvoice_allowance_line"

    allowance_id: uuid.UUID = Field(primary_key=True)
    seq: int = Field(primary_key=True)
    description: str
    qty: Decimal = _qty()
    unit_price_minor: int = _money(default=None)
    amount: int = _money(default=None)
    tax: int = _money()
    tax_type: str


class EinvoiceVoidRow(SQLModel, table=True):
    __tablename__ = "einvoice_void"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    invoice_id: uuid.UUID
    kind: str
    reason: str
    requested_by: uuid.UUID | None = None
    request_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    corrections: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    status: str
    store_deadline_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    needs_query: bool = False
    send_generation: int = 0
    attempts: int = 0
    last_error_code: str | None = None
    last_error_message: str | None = None
    done_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    row_version: int = 1


class EinvoiceChannelModeRow(SQLModel, table=True):
    __tablename__ = "einvoice_channel_mode"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    channel_account_id: uuid.UUID
    invoice_mode: str
    effective_from: datetime = tz(nullable=False)  # type: ignore[assignment]
    set_by: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class EinvoiceTrialRow(SQLModel, table=True):
    __tablename__ = "einvoice_trial"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    kind: str
    number: str | None = None
    random_number: str | None = None
    issued_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    status: str
    last_error_message: str | None = None
    created_by: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class EinvoicePlatformReminderRow(SQLModel, table=True):
    __tablename__ = "einvoice_platform_reminder"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    request_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    label: str
    amount: int = _money(default=None)
    status: str = "open"
    invoice_id: uuid.UUID | None = None
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class EinvoiceReconcileRunRow(SQLModel, table=True):
    """每日字軌比對（migration 000308）：每家公司每天一列。"""

    __tablename__ = "einvoice_reconcile_run"

    company_id: uuid.UUID = Field(primary_key=True)
    run_on: date = Field(primary_key=True)
    ok: bool
    detail: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
