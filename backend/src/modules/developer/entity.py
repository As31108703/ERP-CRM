"""開發者的資料列（子專案 5 Task 5）：webhook 端點、對外事件與投遞。

三張表兩種模式共用：正式模式屬於公司，模擬模式屬於沙盒工作區（`workspace_id`）。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Column, DateTime, Text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlmodel import Field, SQLModel


def _tz(nullable: bool = True) -> Any:
    return Column(DateTime(timezone=True), nullable=nullable)


class WebhookEndpointRow(SQLModel, table=True):
    """官網接收通知的端點。`secret_enc`／`previous_secret_enc` 是密文，不出現在 repr 與稽核。"""

    __tablename__ = "webhook_endpoint"

    workspace_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    url: str
    events: list[str] = Field(sa_column=Column(ARRAY(Text), nullable=False))
    secret_enc: str
    previous_secret_enc: str | None = None
    previous_expires_at: datetime | None = Field(default=None, sa_column=_tz())
    status: str = "active"
    disabled_reason: str | None = None
    consecutive_failure_since: datetime | None = Field(default=None, sa_column=_tz())
    # 端點斷路器（`delivery.py`）：連續送不到的次數、下一次可以探測的時間
    consecutive_failures: int = 0
    probe_after: datetime | None = Field(default=None, sa_column=_tz())
    created_by: uuid.UUID | None = None
    created_at: datetime = Field(sa_column=_tz(nullable=False))
    row_version: int = 1

    def __repr_args__(self) -> Any:
        hidden = {"secret_enc", "previous_secret_enc"}
        return [(k, v) for k, v in super().__repr_args__() if k not in hidden]


class OutboundEventRow(SQLModel, table=True):
    """對外事件。送出的本文是 `{"id", "type", "created_at", "data": payload}`。"""

    __tablename__ = "outbound_event"

    workspace_id: uuid.UUID
    id: str = Field(primary_key=True)
    type: str
    payload: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    dedup_key: str
    channel_order_ref: str | None = None
    created_at: datetime = Field(sa_column=_tz(nullable=False))


class WebhookDeliveryRow(SQLModel, table=True):
    """一個事件送到一個端點的投遞狀態；`attempt` 是已經嘗試的次數。"""

    __tablename__ = "webhook_delivery"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    workspace_id: uuid.UUID
    endpoint_id: uuid.UUID
    event_id: str
    attempt: int = 0
    # 這一輪排程開始前已送過的次數（手動重送開始新的一輪）
    round_base_attempt: int = 0
    status: str = "pending"
    first_attempt_at: datetime | None = Field(default=None, sa_column=_tz())
    last_attempt_at: datetime | None = Field(default=None, sa_column=_tz())
    next_attempt_at: datetime | None = Field(default=None, sa_column=_tz())
    last_status_code: int | None = None
    last_error: str | None = None
    last_response_excerpt: str | None = None
    delivered_at: datetime | None = Field(default=None, sa_column=_tz())
    created_at: datetime = Field(sa_column=_tz(nullable=False))
