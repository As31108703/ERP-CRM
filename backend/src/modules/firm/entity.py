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
# 事務所角色的白話名稱（後端定義，前端照登；Ruling T13-roles）
FIRM_ROLE_LABELS: dict[str, str] = {FIRM_OWNER: "事務所負責人", FIRM_STAFF: "事務所同仁"}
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
# 與建立公司、接受邀請相同屬於帳號層級的操作，權限宣告為 auth:write；事務所內的授權
# （firm_owner／firm_staff）由 handler 依事務所角色判斷，不在 §5.5 的公司角色權限表內。
# 公司端的委任操作在公司範圍內，走 `CommandPipeline.mutate`，需要 company:manage_engagements
COMMANDS: tuple[Command, ...] = (
    Command("firm.create", "auth:write", "create", cloud_only=True),
    Command("firm.accept", "auth:write", "system", cloud_only=True),
    Command("firm.member_invite", "auth:write", "create", cloud_only=True),
    # 移出事務所：status → removed，紀錄保留
    Command(
        "firm.member_remove", "auth:write", "transition", cloud_only=True, label="移除事務所同仁"
    ),
    Command("firm.engagement_invite", "auth:write", "create", cloud_only=True),
    Command(
        "firm.engagement_invite_revoke",
        "auth:write",
        "transition",
        cloud_only=True,
        label="撤回委任邀請",
    ),
    Command(
        "firm.engagement_accept",
        "auth:write",
        "transition",
        cloud_only=True,
        label="事務所接受委任",
    ),
    Command(
        "firm.engagement_decline",
        "auth:write",
        "transition",
        cloud_only=True,
        label="事務所拒絕委任",
    ),
    Command("firm.engagement_assign", "auth:write", "update", cloud_only=True),
    Command(
        "firm.engagement_end", "auth:write", "transition", cloud_only=True, label="事務所結束委任"
    ),
    Command("engagement.invite", "company:manage_engagements", "create", cloud_only=True),
    Command(
        "engagement.invite_revoke",
        "company:manage_engagements",
        "transition",
        cloud_only=True,
        label="收回委任邀請",
    ),
    Command(
        "engagement.accept",
        "company:manage_engagements",
        "transition",
        cloud_only=True,
        label="接受記帳委任",
    ),
    Command(
        "engagement.decline",
        "company:manage_engagements",
        "transition",
        cloud_only=True,
        label="拒絕記帳委任",
    ),
    Command(
        "engagement.end",
        "company:manage_engagements",
        "transition",
        cloud_only=True,
        label="結束記帳委任",
    ),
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


class EngagementInviteRow(SQLModel, table=True):
    """送出的委任邀請（發起方的寄出紀錄），每個發起方對每個 email 一筆。"""

    __tablename__ = "engagement_invite"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    initiated_by: str
    company_id: uuid.UUID | None = None
    firm_id: uuid.UUID | None = None
    invitee_email: str
    invitee_key: str
    invited_by: uuid.UUID | None = None
    sent_at: datetime = Field(sa_column=_tz())
    revoked_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))


class EngagementRow(SQLModel, table=True):
    __tablename__ = "engagement"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    firm_id: uuid.UUID
    status: str
    initiated_by: str
    invite_id: uuid.UUID | None = None
    invited_by: uuid.UUID | None = None
    created_at: datetime = Field(sa_column=_tz())
    activated_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    ended_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))


class EngagementAssignmentRow(SQLModel, table=True):
    __tablename__ = "engagement_assignment"

    engagement_id: uuid.UUID = Field(primary_key=True)
    account_id: uuid.UUID = Field(primary_key=True)
    assigned_at: datetime = Field(sa_column=_tz())
