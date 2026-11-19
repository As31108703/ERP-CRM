"""通路的資料列（migration `20261104000403_channels_core.sql`）。

- `ChannelConnectionRow`：通路帳號一對一的附表；沒有資料列時視為 `file`、`active`。
- `ChannelOrderRow`：一張平台訂單一列（`(workspace_id, channel_account_id, external_order_id)`
  唯一）。
- `ChannelOrderRevisionRow`：只能新增的修訂紀錄（資料庫 trigger 拒絕刪除，只允許改 `unified`）。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Column
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz

CONNECTIONS = ("file", "api")
# 連線方式的白話名稱（產品常數；通路頁的卡片與精靈都讀後端給的 `connection_label`），
# 以及要有哪一項轉接器能力才能選
CONNECTION_LABELS: dict[str, str] = {"file": "上傳報表", "api": "API 自動抓單"}
CONNECTION_CAPABILITIES: dict[str, str] = {"file": "file_orders", "api": "api_orders"}
CONNECTION_STATUSES = ("active", "paused", "disconnected")
# 連線狀態的白話（產品常數；通路頁讀後端給的 `status_label`）
CONNECTION_STATUS_LABELS: dict[str, str] = {
    "active": "同步中",
    "paused": "已暫停",
    "disconnected": "已中斷：平台拒絕了憑證，請確認授權後按「恢復同步」",
}
# 有訂單寫不進去時（`ingest_failures > 0`）的狀態白話。`ingest_failures` 是失敗的次數（同一張重抓
# 或推播兩次就算兩次），不是訂單張數，所以句子不帶數字；只在記下的那一張成功寫入時清除
INGEST_FAILURE_LABEL = (
    "{status}：最近有訂單無法寫入（最近一張是平台訂單 {order}），"
    "請到平台確認這張訂單的內容，平台更新後會自動重新寫入"
)
DEFAULT_CONNECTION = "file"
DEFAULT_STATUS = "active"


class ChannelConnectionRow(SQLModel, table=True):
    __tablename__ = "channel_connection"

    workspace_id: uuid.UUID = Field(primary_key=True)
    channel_account_id: uuid.UUID = Field(primary_key=True)
    connection: str = DEFAULT_CONNECTION
    status: str = DEFAULT_STATUS
    authorized_until: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    last_synced_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    last_import_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    last_push_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    backoff_until: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    # 抓單或推播時因為訂單本身的問題寫不進去的張數與最近一張（Task 17，作業紀錄）
    ingest_failures: int = 0
    last_failed_order: str | None = None
    last_failed_code: str | None = None
    row_version: int = 1
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class ChannelOrderRow(SQLModel, table=True):
    __tablename__ = "channel_order"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    channel_account_id: uuid.UUID
    external_order_id: str
    status: str
    status_raw: str | None = None
    observed_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    raw_digest: str
    unified: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    money_digest: str
    sales_order_id: uuid.UUID | None = None
    accepted_money_digest: str | None = None
    attention: str | None = None
    attention_params: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False)
    )
    public_version: int = 0
    pii_masked_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class ChannelOrderRevisionRow(SQLModel, table=True):
    __tablename__ = "channel_order_revision"

    id: int | None = Field(
        default=None, sa_column=Column(BigInteger, primary_key=True, autoincrement=True)
    )
    workspace_id: uuid.UUID
    channel_order_id: uuid.UUID
    at: datetime = tz(nullable=False)  # type: ignore[assignment]
    origin: str
    raw_digest: str
    status_before: str | None = None
    status_after: str
    unified: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    note: str | None = None
