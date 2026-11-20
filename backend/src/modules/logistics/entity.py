"""物流的資料列與常數（migration `20261104000407_logistics.sql`，細部設計 §5.5、§5.10）。

- `LogisticsAccountRow`：一家公司的一個物流服務帳號；`route_token` 是貨態通知網址的隨機路由碼。
- `ConsignmentRow`：一張託運單或超商寄件單。
- `ConsignmentEventRow`：只能新增的貨態紀錄（資料庫 trigger 拒絕修改與刪除）。

狀態：`STATUSES`；終結狀態 `TERMINAL`（`delivered`、`returned`、`void`）。狀態只往前推進
（`advances(目前, 新)`）：`returning` 之後只能 `returned`；終結之後不再改變；`void` 只由作廢命令
設定。這裡只放常數與資料列，不 import 其他業務模組（通路的分派也讀這些常數）。
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ARRAY, BigInteger, Column, FetchedValue, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz

MODULE = "logistics"

PROVIDERS = ("ecpay", "tcat", "hct", "platform", "manual")
ENVIRONMENTS = ("test", "live")
CONNECTIONS = ("api", "file")
ACCOUNT_STATUSES = ("active", "paused")
SERVICES = ("home", "cvs_c2c", "cvs_b2c")
SOURCES = ("push", "poll", "file", "manual", "platform")
# 貨態查詢（`logistics.poll_tracking`）的間隔；畫面的說明句由後端依這個值產生
STATUS_POLL_EVERY = timedelta(hours=6)

STATUSES = (
    "requested",
    "created",
    "in_transit",
    "arrived_store",
    "delivered",
    "returning",
    "returned",
    "failed",
    "void",
)
TERMINAL = frozenset({"delivered", "returned", "void"})
# 結案（寫 closed_at）的狀態
CLOSING = frozenset({"delivered", "returned"})
# 可以作廢的狀態（還沒交寄）
VOIDABLE = frozenset({"requested", "created"})
# 狀態的先後；數字大的才能取代小的（`returning` 之後只能 `returned`，見 `advances`）
_RANK: dict[str, int] = {
    "requested": 0,
    "created": 1,
    "failed": 2,
    "in_transit": 3,
    "arrived_store": 4,
    "returning": 5,
    "delivered": 6,
    "returned": 6,
}

# 宅配送達：買方不必取貨，用「已送達」（超商是「已取貨」，SP6 使用者決定）
HOME_DELIVERED_LABEL = "已送達"
STATUS_LABELS: dict[str, str] = {
    "requested": "建立中",
    "created": "已建立寄件單",
    "in_transit": "運送中",
    "arrived_store": "已到店",
    "delivered": "已取貨",  # 超商取貨；宅配見 HOME_DELIVERED_LABEL（labels.status_label）
    "returning": "退回中",
    "returned": "已退回",
    "failed": "建立失敗",
    "void": "已作廢",
}

# 事件（`evt_business_event`）；通路的官網分派讀這兩種
TRACKING_ATTACHED = "consignment.tracking_attached"
STATUS_CHANGED = "consignment.status_changed"
DOC_KIND = "consignment"


def advances(current: str, new: str | None) -> bool:
    """`new` 能不能取代 `current`：只往前推進；終結狀態不再改變；`returning` 之後只能
    `returned`；`void` 不經貨態設定。"""
    if new is None or new == current or new == "void" or current in TERMINAL:
        return False
    if current == "returning":
        return new == "returned"
    return _RANK.get(new, -1) > _RANK.get(current, -1)


class LogisticsAccountRow(SQLModel, table=True):
    __tablename__ = "logistics_account"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    provider: str
    display_name: str
    merchant_ref: str | None = None
    environment: str = "live"
    connection: str = "file"
    status: str = "active"
    route_token: str
    services: list[str] = Field(default_factory=list, sa_column=Column(ARRAY(Text), nullable=False))
    b2c_verified: bool = False
    sender: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    seq: int | None = Field(
        default=None,
        sa_type=BigInteger,  # type: ignore[call-overload]
        sa_column_kwargs={"server_default": FetchedValue(), "nullable": False},
    )
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class ConsignmentRow(SQLModel, table=True):
    __tablename__ = "consignment"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    channel_order_id: uuid.UUID | None = None
    sales_order_id: uuid.UUID | None = None
    shipment_id: uuid.UUID | None = None
    logistics_account_id: uuid.UUID | None = None
    provider: str
    carrier: str
    service: str
    provider_ref: str | None = None
    merchant_trade_no: str | None = None
    tracking_number: str | None = None
    cvs_payment_no: str | None = None
    cvs_store: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB))
    cod_amount: int | None = None
    status: str
    needs_query: bool = False
    attempts: int = 0
    last_error: str | None = None
    label_printed_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    last_polled_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    closed_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]


class ConsignmentEventRow(SQLModel, table=True):
    __tablename__ = "consignment_event"

    id: int | None = Field(
        default=None, sa_column=Column(BigInteger, primary_key=True, autoincrement=True)
    )
    workspace_id: uuid.UUID
    consignment_id: uuid.UUID
    provider_status_code: str
    status: str | None = None
    occurred_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    message: str | None = None
    source: str
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
