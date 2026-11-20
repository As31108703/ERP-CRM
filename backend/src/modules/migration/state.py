"""開帳狀態（細部設計 §5.3.9 `mig_settings`，每家公司一列）。

- `not_started`：建立公司時由掛鉤 `"migration.settings"` 在同一個交易寫入。
- `in_progress`：第一批搬遷資料寫入時（`mark_in_progress`，由各搬遷種類的 commit 呼叫）。
- `completed`：完成開帳（Task 6）；重新開帳回到 `in_progress`。
SP6 上線前已存在的公司由 migration 回填為 `completed`（計畫裁定 12）。

`opening_completed(db, company_id)` 是藍圖 #66 的 `migration.api.opening_completed`：開帳月的成本
結算與月結前置條件用它（Task 6 登記）。沒有這一列時視為 False。

開帳日本身不在這裡，存在子專案 2 的 `erp_company_setting.opening_date`。
"""

import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import Field, Session, SQLModel

from src.core.problem import Problem
from src.modules.company import hooks
from src.platform import audit
from src.platform.context import CommandContext, WorkspaceRow

HOOK_NAME = "migration.settings"
NOT_STARTED = "not_started"
IN_PROGRESS = "in_progress"
COMPLETED = "completed"
STATUSES = (NOT_STARTED, IN_PROGRESS, COMPLETED)


class MigSettingsRow(SQLModel, table=True):
    __tablename__ = "mig_settings"

    company_id: uuid.UUID = Field(primary_key=True)
    opening_status: str = NOT_STARTED
    completed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    completed_by: uuid.UUID | None = None
    reopened_count: int = 0
    # 使用者按「我沒有這類資料，略過」的搬遷種類
    skipped: list[str] = Field(
        default_factory=list, sa_column=Column(ARRAY(String), nullable=False)
    )
    row_version: int = 1


audit.register_table(
    MigSettingsRow.__tablename__,
    ("opening_status", "completed_at", "completed_by", "reopened_count", "skipped"),
)
audit.register_target("migration", "資料搬遷")


def ensure(db: Session, company_id: uuid.UUID) -> MigSettingsRow:
    """公司的開帳狀態列（加列鎖讀取）；沒有時建立 `not_started`。"""
    row = db.get(MigSettingsRow, company_id, with_for_update=True, populate_existing=True)
    if row is None:
        row = MigSettingsRow(company_id=company_id)
        db.add(row)
        db.flush()
    return row


def read(db: Session, company_id: uuid.UUID) -> MigSettingsRow | None:
    """唯讀查詢（不加鎖、不建立）。"""
    return db.get(MigSettingsRow, company_id)


def mark_in_progress(ctx: CommandContext) -> None:
    """`not_started` 時改為 `in_progress`；其他狀態不動。"""
    row = ensure(ctx.db, ctx.require_workspace().id)
    if row.opening_status == NOT_STARTED:
        row.opening_status = IN_PROGRESS
        row.row_version += 1
        ctx.db.add(row)


def opening_completed_problem() -> Problem:
    """已完成開帳時，改動期初資料（上傳、寫入、作廢、略過步驟）的 409。"""
    return Problem(
        409,
        "opening_completed",
        "已經完成開帳，期初資料已鎖定。要修改請先『重新開帳』",
    )


def opening_completed(db: Session, company_id: uuid.UUID, *, share_lock: bool = False) -> bool:
    """公司是否已完成開帳；沒有開帳狀態列時為 False。`share_lock`：開帳狀態列加共享鎖
    （成本結算與月結的前置條件用，與完成、重新開帳的 FOR UPDATE 互斥）。"""
    if share_lock:
        row = db.get(
            MigSettingsRow, company_id, with_for_update={"read": True}, populate_existing=True
        )
    else:
        row = db.get(MigSettingsRow, company_id)
    return row is not None and row.opening_status == COMPLETED


def require_not_completed(ctx: CommandContext) -> None:
    """搬遷的寫入（背景 commit）開始時：鎖住開帳狀態列再檢查，已完成開帳 409
    `opening_completed`。與完成開帳（同一列的 FOR UPDATE）依序執行，完成後不會再寫入期初資料。"""
    if ensure(ctx.db, ctx.require_workspace().id).opening_status == COMPLETED:
        raise opening_completed_problem()


def _create_settings(db: Session, company: WorkspaceRow, _now: datetime) -> None:
    db.add(MigSettingsRow(company_id=company.id, opening_status=NOT_STARTED))


hooks.register(HOOK_NAME, _create_settings)
