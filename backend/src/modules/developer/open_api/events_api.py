"""補查通知事件（`GET /events`，子專案 5 §5.11）：給漏收 webhook 的官網。

- 只回最近 30 天、型別屬於 `WEBHOOK_EVENTS` 的 `outbound_event`（測試事件 `ping` 不列）；
  `since` 早於 30 天前時以 30 天前為準。
- 每一筆與 webhook 送出的本文相同：`{id, type, created_at, data}`。
- 依事件 id 由舊到新（id 是時間排序的）；`cursor` 是上一頁最後一筆的 id。
"""

import re
from datetime import timedelta
from typing import Any

from sqlmodel import col, select

from src.core import clock
from src.modules.developer.entity import OutboundEventRow
from src.modules.developer.open_api.query import parse_limit, parse_time, query_invalid
from src.modules.developer.webhooks import WEBHOOK_EVENTS
from src.platform.context import CommandContext

RETENTION = timedelta(days=30)
_EVENT_ID_RE = re.compile(r"evt_[0-9A-HJKMNP-TV-Z]{26}", re.ASCII)
# 事件 id 以位元組順序比較（Crockford base32 的字元順序就是 ASCII 順序，與時間先後一致）
_ID = col(OutboundEventRow.id).collate("C")


def event_body(event: OutboundEventRow) -> dict[str, Any]:
    """與 `outbound.body_bytes` 相同的內容（JSON 物件）。"""
    return {
        "id": event.id,
        "type": event.type,
        "created_at": clock.iso(event.created_at),
        "data": event.payload,
    }


def events(
    ctx: CommandContext, since: str | None, cursor: str | None, limit: str | None
) -> dict[str, Any]:
    n = parse_limit(limit)
    floor = ctx.now - RETENTION
    start = parse_time(since)
    if start is None or start < floor:
        start = floor
    stmt = select(OutboundEventRow).where(
        OutboundEventRow.workspace_id == ctx.require_workspace().id,
        col(OutboundEventRow.type).in_(WEBHOOK_EVENTS),
        col(OutboundEventRow.created_at) >= start,
    )
    if cursor:
        if _EVENT_ID_RE.fullmatch(cursor) is None:
            raise query_invalid()
        stmt = stmt.where(_ID > cursor)
    rows = list(ctx.db.exec(stmt.order_by(_ID).limit(n + 1)).all())
    more = len(rows) > n
    rows = rows[:n]
    return {
        "items": [event_body(r) for r in rows],
        "next_cursor": rows[-1].id if more else None,
    }
