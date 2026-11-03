"""新手引導的資料列：每個工作區至多一列引導狀態。"""

import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime
from sqlmodel import Field, SQLModel

from src.platform.context import CommandContext

GUIDED = "guided"
FULL = "full"


def _tz() -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=False)


class GuideStateRow(SQLModel, table=True):
    """引導模式、選定的流程，以及引導開始（或重新開啟）時的工作區版本。"""

    __tablename__ = "guide_state"

    workspace_id: uuid.UUID = Field(primary_key=True)
    mode: str
    flow: str | None = None
    started_version: int
    created_at: datetime = Field(sa_column=_tz())
    updated_at: datetime = Field(sa_column=_tz())


def current_version(ctx: CommandContext) -> int:
    """引導判定用的「目前版本」：模擬模式是 session 版本，正式模式是公司的 seq。"""
    if ctx.mode == "production":
        return ctx.require_workspace().seq
    assert ctx.session_row is not None
    return ctx.session_row.version


def add_state(ctx: CommandContext, mode: str) -> GuideStateRow:
    """替目前工作區建立引導狀態，起點為目前的 session 版本（建立工作區與匯入共用）。

    建立工作區時，命令管線在 handler 之後才把版本號加一，且 setup 不寫 history，
    因此之後的業務命令版本一定大於這裡記下的版本。

    正式模式沒有 session 版本，起點是公司目前的命令序號 `workspace.seq`。"""
    row = GuideStateRow(
        workspace_id=uuid.UUID(ctx.workspace_id),
        mode=mode,
        started_version=current_version(ctx),
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    return row
