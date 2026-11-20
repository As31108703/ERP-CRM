"""雲端版方案與訂閱的資料表（migration `20261104000504_billing.sql`）。

金額一律是整數元、未稅（帳單的稅額由 Task 9 依 `core/tax.py` 計算）。時間一律是 UTC。
"""

import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import Field, SQLModel

from src.platform import audit

# 訂閱狀態（細部設計 §5.5.2 的圖）
TRIALING = "trialing"
ACTIVE = "active"
PAST_DUE = "past_due"
READ_ONLY = "read_only"
CANCELLED = "cancelled"
SUSPENDED = "suspended"
CLOSED = "closed"
STATUSES = (TRIALING, ACTIVE, PAST_DUE, READ_ONLY, CANCELLED, SUSPENDED, CLOSED)
# 統一編號已釋出的暫停（平台釋出被先佔的統一編號，計畫裁定 17b）：`suspended_reason` 的值；
# 與停用一樣 90 天後刪除（`billing.purge`）
TAX_ID_RELEASED = "tax_id_released"
# 不能寫入的狀態（`Limits.write_allowed = False`）
READ_ONLY_STATUSES = frozenset({READ_ONLY, CANCELLED, SUSPENDED, CLOSED})

MONTHLY = "monthly"
YEARLY = "yearly"
CYCLES = (MONTHLY, YEARLY)
CYCLE_LABELS = {MONTHLY: "月繳", YEARLY: "年繳"}


def _ts(nullable: bool = True) -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=nullable)


class PlanRow(SQLModel, table=True):
    __tablename__ = "billing_plan"

    code: str = Field(primary_key=True)
    name: str
    monthly_price: int = 0
    yearly_price: int = 0
    extra_seat_monthly_price: int = 0
    extra_seat_yearly_price: int = 0
    seats: int | None = None
    record_limit: int | None = None
    rate_limit_per_minute: int = 600
    modules: list[str] = Field(
        default_factory=list, sa_column=Column(ARRAY(String), nullable=False)
    )
    api_keys: int | None = None
    active: bool = True
    sort: int = 0


class SubscriptionRow(SQLModel, table=True):
    __tablename__ = "billing_subscription"

    company_id: uuid.UUID = Field(primary_key=True)
    plan_code: str
    cycle: str = MONTHLY
    extra_seats: int = 0
    status: str
    read_only_reason: str | None = None
    created_by: uuid.UUID | None = None
    trial_ends_at: datetime | None = Field(default=None, sa_column=_ts())
    current_period_start: datetime | None = Field(default=None, sa_column=_ts())
    current_period_end: datetime | None = Field(default=None, sa_column=_ts())
    grace_ends_at: datetime | None = Field(default=None, sa_column=_ts())
    cancel_requested_at: datetime | None = Field(default=None, sa_column=_ts())
    read_only_until: datetime | None = Field(default=None, sa_column=_ts())
    purge_after: datetime | None = Field(default=None, sa_column=_ts())
    pending_plan_code: str | None = None
    pending_cycle: str | None = None
    pending_extra_seats: int | None = None
    suspended_reason: str | None = None
    # 平台停權前的狀態與唯讀原因（Task 11），解除停權時還原；不是平台停權時為空
    suspended_from_status: str | None = None
    suspended_from_reason: str | None = None
    suspended_at: datetime | None = Field(default=None, sa_column=_ts())
    row_version: int = 1
    updated_at: datetime = Field(sa_column=_ts(nullable=False))


class ReminderLogRow(SQLModel, table=True):
    __tablename__ = "billing_reminder_log"

    company_id: uuid.UUID = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    period_key: str = Field(primary_key=True)
    sent_at: datetime = Field(sa_column=_ts(nullable=False))


# 公司的稽核紀錄：訂閱的變動（選擇方案、狀態轉換）記下前後值
audit.register_table(
    SubscriptionRow.__tablename__,
    (
        "plan_code",
        "cycle",
        "extra_seats",
        "status",
        "read_only_reason",
        "trial_ends_at",
        "current_period_start",
        "current_period_end",
        "grace_ends_at",
        "cancel_requested_at",
        "read_only_until",
        "purge_after",
        "pending_plan_code",
        "pending_cycle",
        "pending_extra_seats",
    ),
)
audit.register_target("billing", "方案與帳單")
