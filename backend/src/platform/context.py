"""平台資料列與命令執行時的 context。"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import ARRAY, Column, DateTime, Text
from sqlmodel import Field, Session, SQLModel

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem

if TYPE_CHECKING:
    from src.modules.auth.entity import AccountRow, AuthSessionRow
    from src.platform.integrations.apikeys import ApiKeyRow


def _tz() -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=False)


def _now() -> datetime:
    # 透過模組屬性呼叫，測試以 monkeypatch 改 clock.utcnow 時一併生效
    return clock.utcnow()


class WorkspaceSessionRow(SQLModel, table=True):
    """一個瀏覽器的 session：cookie 權杖的 sha256、csrf、版本號與速率視窗。"""

    __tablename__ = "workspace_session"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    token_hash: str
    csrf: str
    version: int = 0
    last_seen_at: datetime = Field(default_factory=_now, sa_column=_tz())
    rate_start: datetime = Field(default_factory=_now, sa_column=_tz())
    rate_count: int = 0
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())


class WorkspaceRow(SQLModel, table=True):
    """模擬工作區（有 session_id）或正式模式的公司（沒有 session_id、有統一編號）。"""

    __tablename__ = "workspace"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    session_id: uuid.UUID | None = None
    generation_id: str
    industry: str
    company_name: str
    modules: list[str] = Field(sa_column=Column(ARRAY(Text), nullable=False))
    template_version: int
    schema_version: int = 1
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())
    # 正式模式：統一編號、命令序號（每個命令加 1）、封存時間
    tax_id: str | None = None
    seq: int = 0
    archived_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # 統一編號已釋出（停用期滿刪除或平台釋出）：不再占用統一編號，同一個統一編號可以再建立公司
    tax_id_released_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class HistoryRow(SQLModel, table=True):
    __tablename__ = "history"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    action: str
    result: str | None = None
    version: int
    created_at: datetime = Field(default_factory=_now, sa_column=_tz())
    # 正式模式的命令序號（= workspace.seq）；模擬模式為 None
    seq: int | None = None


@dataclass
class CommandContext:
    """命令與讀取共用的 context。

    模擬模式：`session_row` 是瀏覽器的 workspace_session，`workspace` 是它的工作區。
    正式模式：`session_row` 為 None；身分是 `account`／`auth_session`，`workspace` 是請求
    `X-Company-Id` 指定、且帳號有權存取的公司，`roles` 是每次請求重新計算的有效角色，
    以記帳士身分進入時 `firm_id` 是事務所。
    系統身分（`actor_kind="system"`）：沒有帳號與工作階段，`workspace` 是工作所屬的公司。
    API 金鑰身分（`actor_kind="api_key"`，`pipeline.run_api_key`／`api_key_read`）：沒有帳號與
    工作階段，`workspace` 是金鑰所屬的公司（模擬模式是沙盒金鑰的工作區），`api_key_id`／
    `api_key` 是這把金鑰。
    平台支援人員（`actor_kind="platform_operator"`，`pipeline.company_read` 的支援分支）：只能讀取，
    沒有帳號與工作階段，`workspace` 是支援授權的公司。"""

    db: Session
    session_row: WorkspaceSessionRow | None
    workspace: WorkspaceRow | None
    now: datetime
    settings: Settings
    mode: str = "simulation"
    account: "AccountRow | None" = None
    auth_session: "AuthSessionRow | None" = None
    roles: frozenset[str] = frozenset()
    firm_id: uuid.UUID | None = None
    # 正式模式：提交之後才寄出的信（收件者, 主旨, 內容），以背景工作送出
    mails: list[tuple[str, str, str]] = field(default_factory=list)
    # 正式模式：命令執行中加入的提醒（`{code, label, ...}`），放在寫入回應的 `warnings`
    warnings: list[dict[str, Any]] = field(default_factory=list)
    # 身分種類：account（帳號）；背景工作以 system 進入命令管線（`pipeline.run_system`），
    # 這時 `account` 為 None，`on_behalf_of_account_id` 是觸發工作的人（排程觸發時為 None）
    actor_kind: str = "account"
    on_behalf_of_account_id: uuid.UUID | None = None
    # API 金鑰身分（`actor_kind="api_key"`）：呼叫的金鑰；其他身分為 None
    api_key_id: uuid.UUID | None = None
    api_key: "ApiKeyRow | None" = None
    # 平台支援人員的唯讀身分（`actor_kind="platform_operator"`，子專案 6 Task 12）：沒有帳號與
    # 工作階段，`roles` 是 `{"platform_support"}`；記下營運人員與依據的支援授權
    platform_operator_id: uuid.UUID | None = None
    support_grant_id: int | None = None
    # 只在第一次執行時回給客戶端一次的值（例如新建金鑰的原文，`{"key": …}`）：放在寫入回應的
    # `reveal`，不寫入收據、history 與稽核；重送（replayed）時沒有
    reveal: dict[str, str] | None = None
    # 邀請信因收件人額度延後寄出（子專案 6 計畫裁定 19）：寫入回應加 `mail_deferred: true`；
    # 重送（replayed）時沒有
    mail_deferred: bool = False

    @property
    def workspace_id(self) -> str:
        """目前工作區的 id 字串；沒有工作區時拋出 RuntimeError（應先以 needs_workspace 擋下）。"""
        if self.workspace is None:
            raise RuntimeError("此命令需要工作區")
        return str(self.workspace.id)

    def require_workspace(self) -> WorkspaceRow:
        """目前的工作區；沒有工作區時 409 workspace_missing（讀取與寫入共用的閘）。"""
        if self.workspace is None:
            raise Problem(409, "workspace_missing", "請先建立工作區")
        return self.workspace
