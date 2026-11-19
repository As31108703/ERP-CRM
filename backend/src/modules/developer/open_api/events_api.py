"""補查通知事件（`GET /events`，子專案 5 §5.11）：給漏收 webhook 的官網。

- 只回最近 30 天、型別屬於 `WEBHOOK_EVENTS` 的 `outbound_event`（測試事件 `ping` 不列）；
  `since` 早於 30 天前時以 30 天前為準。
- 只回**這把金鑰綁定的官網**的訂單事件（`outbound_event.channel_order_ref` 是官網訂單的 id，
  必須是這個官網的 `channel_order`；沙盒是這個工作區的沙盒訂單，見 `page`），與
  `GET /orders` 的範圍相同；金鑰沒有綁定官網時是空清單。webhook 端點則是公司層級
  （細部設計 §5.5）：一家公司有多個官網時，每個端點都會收到所有官網的事件，請以
  `data.order.external_order_id` 過濾。
- 每一筆與 webhook 送出的本文相同：`{id, type, created_at, data}`。
- 依事件 id 由舊到新（id 的前 10 個字元是毫秒時間，以位元組順序比較）；`cursor` 是上一頁最後
  一筆的 id。
- 提交延遲（裁定 M-4）：事件 id 的時間在發布當下產生，交易可能稍後才提交。為了不讓較晚提交、
  id 卻比游標小的事件被跳過，只回 id 時間早於「現在 − `COMMIT_LAG`」的事件：游標之前的事件
  都已經提交（發布事件的交易都是短交易，遠少於 `COMMIT_LAG`）。代價是剛發生的事件要等
  `COMMIT_LAG` 之後才查得到（webhook 照常即時送出）。
"""

import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Text, cast
from sqlmodel import col, select

from src.core import clock
from src.modules.channels.entity import ChannelOrderRow
from src.modules.developer.entity import OutboundEventRow
from src.modules.developer.open_api.orders import key_account_id
from src.modules.developer.open_api.query import parse_limit, parse_time, query_invalid
from src.modules.developer.outbound import event_id_floor
from src.modules.developer.webhooks import WEBHOOK_EVENTS
from src.platform.context import CommandContext

RETENTION = timedelta(days=30)
COMMIT_LAG = timedelta(seconds=60)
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


def visible_before(now: datetime) -> str:
    """可以回傳的事件 id 上界（不含）：id 時間早於 `now − COMMIT_LAG`。"""
    return event_id_floor(now - COMMIT_LAG)


def events(
    ctx: CommandContext, since: str | None, cursor: str | None, limit: str | None
) -> dict[str, Any]:
    """正式模式：這把金鑰綁定的官網的訂單事件。"""
    account_id = key_account_id(ctx)
    refs = None
    if account_id is not None:
        refs = select(cast(ChannelOrderRow.id, Text)).where(
            ChannelOrderRow.workspace_id == ctx.require_workspace().id,
            ChannelOrderRow.channel_account_id == account_id,
        )
    return page(ctx, since, cursor, limit, refs)


def page(
    ctx: CommandContext,
    since: str | None,
    cursor: str | None,
    limit: str | None,
    refs: Any,
) -> dict[str, Any]:
    """`refs` 是範圍內訂單 id（文字）的子查詢，事件的 `channel_order_ref` 必須在其中；None 表示
    沒有範圍（空清單）。沙盒後端以沙盒訂單呼叫同一個函式，分頁、視窗與輸出完全相同。"""
    n = parse_limit(limit)
    floor = ctx.now - RETENTION
    start = parse_time(since)
    if start is None or start < floor:
        start = floor
    if cursor and _EVENT_ID_RE.fullmatch(cursor) is None:
        raise query_invalid()
    if refs is None:
        return {"items": [], "next_cursor": None}
    stmt = select(OutboundEventRow).where(
        OutboundEventRow.workspace_id == ctx.require_workspace().id,
        col(OutboundEventRow.channel_order_ref).in_(refs),
        col(OutboundEventRow.type).in_(WEBHOOK_EVENTS),
        col(OutboundEventRow.created_at) >= start,
        _ID < visible_before(ctx.now),
    )
    if cursor:
        stmt = stmt.where(_ID > cursor)
    rows = list(ctx.db.exec(stmt.order_by(_ID).limit(n + 1)).all())
    more = len(rows) > n
    rows = rows[:n]
    return {
        "items": [event_body(r) for r in rows],
        "next_cursor": rows[-1].id if more else None,
    }
