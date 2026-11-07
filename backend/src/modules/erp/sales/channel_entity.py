"""通路帳號（一個賣場或一個官網）；子專案 3、4、5 都以它的 `id` 為權威鍵。"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, FetchedValue
from sqlmodel import Field, SQLModel

from src.modules.erp.common.master import tz


class ChannelAccountRow(SQLModel, table=True):
    __tablename__ = "sal_channel_account"

    company_id: uuid.UUID = Field(primary_key=True)
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    kind: str
    display_name: str
    external_shop_id: str | None = None
    default_warehouse_id: uuid.UUID | None = None
    archived_at: datetime | None = tz(nullable=True)  # type: ignore[assignment]
    row_version: int = 1
    created_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = tz(nullable=False)  # type: ignore[assignment]
    seq: int | None = Field(
        default=None,
        sa_type=BigInteger,  # type: ignore[call-overload]
        sa_column_kwargs={"server_default": FetchedValue(), "nullable": False},
    )
