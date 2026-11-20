"""平台營運人員、工作階段與邀請（migration `20261104000506_platform_admin.sql`），以及角色權限表。

權限表（細部設計 §5.5.7）是產品規則：每個能力列出可以使用的角色，路由依能力檢查，
`GET /api/v1/platform/me` 也依它回傳 `capabilities`（前端依此顯示或隱藏操作，preflight R-28）。
"""

import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime
from sqlmodel import Field, SQLModel

from src.core import clock

OPERATOR = "operator"
BILLING = "billing"
ADMIN = "admin"
ROLES = (OPERATOR, BILLING, ADMIN)
# 角色的白話名稱（平台後台照登，前端不另外維護對照表）
ROLE_LABELS = {OPERATOR: "營運客服", BILLING: "帳務", ADMIN: "管理員"}

# 能力 → 可以使用的角色（§5.5.7 權限表逐列）
COMPANIES_READ = "companies.read"
HEALTH_READ = "health.read"
BILLS_MANAGE = "bills.manage"
COMPANIES_MANAGE = "companies.manage"
OPERATORS_MANAGE = "operators.manage"
PLANS_MANAGE = "plans.manage"
SUPPORT_VIEW = "support.view"
LEGAL_MANAGE = "legal.manage"
INCIDENTS_MANAGE = "incidents.manage"
TAX_ID_CLAIMS_MANAGE = "tax_id_claims.manage"
CAPABILITIES: dict[str, frozenset[str]] = {
    # 公司清單：名稱、統編、方案、狀態、成員數、各集合筆數、最後活動時間、建立時間
    COMPANIES_READ: frozenset({OPERATOR, BILLING, ADMIN}),
    # 平台健康：備份與演練結果、背景工作延遲、錯誤率
    HEALTH_READ: frozenset({OPERATOR, ADMIN}),
    # 帳單：開立、登記收款、作廢帳單
    BILLS_MANAGE: frozenset({BILLING, ADMIN}),
    # 改方案、延長試用、停權與解除
    COMPANIES_MANAGE: frozenset({ADMIN}),
    # 營運人員管理、方案設定
    OPERATORS_MANAGE: frozenset({ADMIN}),
    PLANS_MANAGE: frozenset({ADMIN}),
    # 以支援授權查看公司資料（需公司授權；Task 12 實作）
    SUPPORT_VIEW: frozenset({OPERATOR, ADMIN}),
    # 條款發布、個資事故、統一編號申請的審核與釋出（子專案 6 Task 21）
    LEGAL_MANAGE: frozenset({ADMIN}),
    INCIDENTS_MANAGE: frozenset({ADMIN}),
    TAX_ID_CLAIMS_MANAGE: frozenset({ADMIN}),
}


def roles_for(capability: str) -> frozenset[str]:
    return CAPABILITIES[capability]


def role_label(role: str) -> str:
    return ROLE_LABELS.get(role, role)


def role_options() -> list[dict[str, str]]:
    """邀請營運人員時可以選的角色 `[{value, label}]`。"""
    return [{"value": r, "label": ROLE_LABELS[r]} for r in ROLES]


def capabilities_of(role: str) -> list[str]:
    return sorted(name for name, roles in CAPABILITIES.items() if role in roles)


def _tz(nullable: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=nullable)


def _now() -> datetime:
    return clock.utcnow()


class OperatorRow(SQLModel, table=True):
    __tablename__ = "platform_operator"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # 比對鍵（去除前後空白後 casefold）
    email: str
    display_name: str
    password_hash: str
    totp_secret_enc: str
    totp_last_step: int | None = None
    role: str
    disabled_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())


class PlatformSessionRow(SQLModel, table=True):
    __tablename__ = "platform_session"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    token_hash: str
    operator_id: uuid.UUID
    csrf: str
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())
    last_seen_at: datetime = Field(default_factory=_now, sa_column=_tz())
    reauth_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    reauth_failures: int = 0


class InviteRow(SQLModel, table=True):
    __tablename__ = "platform_invite"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    email: str
    role: str
    token_hash: str
    totp_secret_enc: str
    expires_at: datetime = Field(sa_column=_tz())
    accepted_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    revoked_at: datetime | None = Field(default=None, sa_column=_tz(nullable=True))
    invited_by: uuid.UUID
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())
