"""對外事件（子專案 5 §5.12）：寫入 `outbound_event`，並為每個訂閱的端點建立投遞與背景工作。

兩種模式都可用（沙盒也送 webhook），不經事件紀錄（`platform/events`）：呼叫端在自己的命令或
事件讀取方的交易裡呼叫 `publish`，事件、投遞與背景工作與業務資料一起提交或一起回滾。

- 事件 id：`evt_` 加 26 字元 Crockford base32 的時間排序 id（前 48 位元是毫秒時間，後 80 位元
  隨機），新的事件排在後面。
- `dedup_key` 在同一家公司內唯一：同一件事重複發布時回 None，不再建立投遞。
- 送出的本文是 `{"id", "type", "created_at", "data"}`，以 `body_bytes` 產生（鍵排序、不轉義
  中文、沒有多餘空白）；同一次送出的簽章與內容用同一份 bytes。
- `ping`（測試事件）只送到指定的端點；其他事件送到所有訂閱它的啟用中端點（指定
  `endpoint_id` 時只送那一個）。
- 正式模式的公司已封存或關閉了 developer 模組時，事件照樣寫入（之後補查用），但不建立任何
  投遞，也不排背景工作；回傳值仍是事件 id。呼叫端（例如 Task 8 的事件分派）不必自己檢查模組。
"""

import json
import secrets
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import col, select

from src.core import clock
from src.modules.developer import common
from src.modules.developer.entity import OutboundEventRow, WebhookDeliveryRow, WebhookEndpointRow
from src.platform import jobs
from src.platform.context import CommandContext

PING = "ping"
DELIVER_KIND = "developer.deliver_webhook"
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _base32(value: int, width: int) -> str:
    out = []
    for _ in range(width):
        value, digit = divmod(value, 32)
        out.append(_CROCKFORD[digit])
    return "".join(reversed(out))


def new_event_id() -> str:
    """`evt_` 加 26 字元：10 字元毫秒時間（48 位元）與 16 字元隨機值（80 位元）。"""
    millis = int(clock.utcnow().timestamp() * 1000)
    return f"evt_{_base32(millis, 10)}{_base32(secrets.randbits(80), 16)}"


def event_id_floor(at: datetime) -> str:
    """時間在 `at`（毫秒）之前的事件 id 都比它小（以位元組順序比較）。"""
    millis = int(at.timestamp() * 1000)
    return f"evt_{_base32(millis, 10)}{'0' * 16}"


def body_bytes(event: OutboundEventRow) -> bytes:
    body = {
        "id": event.id,
        "type": event.type,
        "created_at": clock.iso(event.created_at),
        "data": event.payload,
    }
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return text.encode("utf-8")


def deliver_key(delivery_id: int, attempt: int) -> str:
    """第 `attempt` 次送出的背景工作 dedup_key。"""
    return f"deliver:{delivery_id}:{attempt}"


def publish(
    ctx: CommandContext,
    type: str,
    data: dict[str, Any],
    *,
    dedup_key: str,
    channel_order_ref: str | None = None,
    endpoint_id: uuid.UUID | None = None,
) -> str | None:
    """發布一個事件，回傳事件 id；`dedup_key` 重複時回 None（不建立投遞）。

    只能在**短交易**裡呼叫（命令的 handler、事件讀取方的一筆處理）：事件 id 的前 48 位元是呼叫
    當下的毫秒時間，`/events` 的游標與 30 天保存期限都依這個順序。交易拖得越久，提交時這個 id
    就越可能排在其他已經提交、時間較晚的事件前面，以游標補查的官網會漏掉它（審查 T8 m-1）。
    不要在長時間的批次或會呼叫外部服務的交易裡呼叫。"""
    workspace_id = ctx.require_workspace().id
    event_id = new_event_id()
    inserted = ctx.db.execute(
        pg_insert(OutboundEventRow.__table__)  # type: ignore[attr-defined]
        .values(
            workspace_id=workspace_id,
            id=event_id,
            type=type,
            payload=data,
            dedup_key=dedup_key,
            channel_order_ref=channel_order_ref,
            created_at=ctx.now,
        )
        .on_conflict_do_nothing(index_elements=["workspace_id", "dedup_key"])
        .returning(OutboundEventRow.__table__.c.id)  # type: ignore[attr-defined]
    ).scalar_one_or_none()
    if inserted is None:
        return None
    if common.is_production(ctx) and common.inactive_reason(ctx.workspace) is not None:
        return event_id
    stmt = select(WebhookEndpointRow).where(
        WebhookEndpointRow.workspace_id == workspace_id,
        WebhookEndpointRow.status == "active",
    )
    if endpoint_id is not None:
        stmt = stmt.where(WebhookEndpointRow.id == endpoint_id)
    elif type == PING:
        return event_id
    else:
        stmt = stmt.where(col(WebhookEndpointRow.events).contains([type]))
    for endpoint in ctx.db.exec(stmt.order_by(col(WebhookEndpointRow.created_at))).all():
        delivery = WebhookDeliveryRow(
            workspace_id=workspace_id,
            endpoint_id=endpoint.id,
            event_id=event_id,
            next_attempt_at=ctx.now,
            created_at=ctx.now,
        )
        ctx.db.add(delivery)
        ctx.db.flush()
        assert delivery.id is not None
        jobs.enqueue(
            ctx,
            DELIVER_KIND,
            {"delivery_id": delivery.id},
            run_after=ctx.now,
            dedup_key=deliver_key(delivery.id, 1),
        )
    return event_id
