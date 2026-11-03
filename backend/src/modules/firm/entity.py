"""記帳事務所、成員、成員邀請、委任與指派的資料列，以及事務所模組的命令宣告。

事務所沒有 ModuleSpec，視為平台功能；命令一律 `cloud_only`，自架版 404
not_available_in_production（細部設計 §5.3：自架版不提供事務所功能）。
"""

import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime
from sqlmodel import Field, SQLModel

from src.platform.commands import Command

MODULE = "firm"

FIRM_OWNER = "firm_owner"
FIRM_STAFF = "firm_staff"
ACTIVE = "active"
REMOVED = "removed"

# 委任狀態：pending → active → ended，另有 declined
PENDING = "pending"
ENDED = "ended"
DECLINED = "declined"
OPEN_STATUSES = (PENDING, ACTIVE)
BY_COMPANY = "company"
BY_FIRM = "firm"

# 事務所端的操作不在公司範圍內（不帶 X-Company-Id），走 `CommandPipeline.auth_write`，
# 權限宣告為 firm:write，handler 依事務所角色（firm_owner／firm_staff）判斷。
# 公司端的委任操作在公司範圍內，走 `CommandPipeline.mutate`，需要 company:manage_engagements
COMMANDS: tuple[Command, ...] = (
    Command("firm.create", "auth:write", "create", cloud_only=True),
    Command("firm.accept", "auth:write", "system", cloud_only=True),
    Command("firm.member_invite", "firm:write", "create", cloud_only=True),
    # 移出事務所：status → removed，紀錄保留
    Command("firm.member_remove", "firm:write", "transition", cloud_only=True),
    Command("firm.engagement_invite", "firm:write", "create", cloud_only=True),
    Command("firm.engagement_accept", "firm:write", "transition", cloud_only=True),
    Command("firm.engagement_decline", "firm:write", "transition", cloud_only=True),
    Command("firm.engagement_assign", "firm:write", "update", cloud_only=True),
    Command("firm.engagement_end", "firm:write", "transition", cloud_only=True),
    Command("engagement.invite", "company:manage_engagements", "create", cloud_only=True),
    Command("engagement.accept", "company:manage_engagements", "transition", cloud_only=True),
    Command("engagement.decline", "company:manage_engagements", "transition", cloud_only=True),
    Command("engagement.end", "company:manage_engagements", "transition", cloud_only=True),
)


def _tz(nullable: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=nullable)


class FirmRow(SQLModel, table=True):
    __tablename__ = "firm"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    name: str
    tax_id: str | None = None
    created_by: uuid.UUID | None = None
    created_at: datetime = Field(sa_column=_tz())


class FirmMemberRow(SQLModel, table=True):
    __tablename__ = "firm_member"

    firm_id: uuid.UUID = Field(primary_key=True)
    account_id: uuid.UUID = Field(primary_key=True)
    role: str
    status: str
    joined_at: datetime = Field(sa_column=_tz())
    removed_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))


class FirmInvitationRow(SQLModel, table=True):
    __tablename__ = "firm_invitation"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    firm_id: uuid.UUID
    email: str
    email_key: str
    token_hash: str
    invited_by: uuid.UUID | None = None
    created_at: datetime = Field(sa_column=_tz())
    expires_at: datetime = Field(sa_column=_tz())
    accepted_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    accepted_by: uuid.UUID | None = None
    revoked_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))


class EngagementRow(SQLModel, table=True):
    __tablename__ = "engagement"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    firm_id: uuid.UUID
    status: str
    initiated_by: str
    invited_by: uuid.UUID | None = None
    created_at: datetime = Field(sa_column=_tz())
    activated_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    ended_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))


class EngagementAssignmentRow(SQLModel, table=True):
    __tablename__ = "engagement_assignment"

    engagement_id: uuid.UUID = Field(primary_key=True)
    account_id: uuid.UUID = Field(primary_key=True)
    assigned_at: datetime = Field(sa_column=_tz())
