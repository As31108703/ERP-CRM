"""公司成員、角色與邀請的資料列，以及公司模組的命令宣告。

命令宣告放在這裡（而不是 router），讓新手引導的步驟資料能從這裡機械推得命令所屬的模組，
不必匯入 router。
"""

import uuid
from datetime import datetime

from sqlalchemy import ARRAY, Column, DateTime, Text
from sqlmodel import Field, SQLModel

from src.platform import audit
from src.platform.commands import Command

MODULE = "company"

ACTIVE = "active"
REMOVED = "removed"

# 公司的命令。建立、接受邀請與切換公司只需要登入（帳號層級的操作，與 auth 的命令相同，
# 權限宣告為 auth:write）；其餘在公司範圍內執行，依 §5.5 檢查權限
COMMANDS: tuple[Command, ...] = (
    Command("company.create", "auth:write", "create"),
    Command("company.accept", "auth:write", "system"),
    Command("company.signup", "auth:write", "create"),
    Command("company.switch", "auth:write", "system"),
    # 統一編號被別人先建立公司時提出申請（子專案 6 計畫裁定 17；只在雲端版）
    Command("company.tax_id_claim", "auth:write", "create", cloud_only=True, label="申請統一編號"),
    Command("company.update", "company:manage", "update"),
    # 建立公司之後啟用模組（SP6 使用者決定 (c)，`company.modules`）
    Command("company.module_enable", "company:manage", "transition", label="啟用模組"),
    Command("company.invite", "company:manage_members", "create"),
    Command("company.member_update", "company:manage_members", "update"),
    # 移除成員是成員資格的狀態轉換（status → removed），紀錄保留
    # 移除成員與作廢邀請只會減少存取權，公司唯讀時照樣可以做（離職同仁不能繼續讀取資料）
    Command(
        "company.member_remove",
        "company:manage_members",
        "transition",
        label="移除成員",
        allowed_when_read_only=True,
    ),
    # 作廢邀請：記下 revoked_at，紀錄保留
    Command(
        "company.invitation_revoke",
        "company:manage_members",
        "transition",
        label="作廢成員邀請",
        allowed_when_read_only=True,
    ),
)

# 稽核紀錄記錄公司資料（`company.update`）的名稱與產業差異
audit.register_table("workspace", ("company_name", "industry"))


def _tz(nullable: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=nullable)


class MembershipRow(SQLModel, table=True):
    __tablename__ = "membership"

    company_id: uuid.UUID = Field(primary_key=True)
    account_id: uuid.UUID = Field(primary_key=True)
    status: str
    joined_at: datetime = Field(sa_column=_tz())
    removed_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))


class MembershipRoleRow(SQLModel, table=True):
    __tablename__ = "membership_role"

    company_id: uuid.UUID = Field(primary_key=True)
    account_id: uuid.UUID = Field(primary_key=True)
    role: str = Field(primary_key=True)


class InvitationRow(SQLModel, table=True):
    __tablename__ = "invitation"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    company_id: uuid.UUID
    email: str
    email_key: str
    roles: list[str] = Field(sa_column=Column(ARRAY(Text), nullable=False))
    token_hash: str
    invited_by: uuid.UUID | None = None
    created_at: datetime = Field(sa_column=_tz())
    expires_at: datetime = Field(sa_column=_tz())
    accepted_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    accepted_by: uuid.UUID | None = None
    revoked_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
