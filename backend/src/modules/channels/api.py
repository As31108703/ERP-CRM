"""通路給其他 Task（檔案匯入、開放 API、輪詢與推播、物流）呼叫的介面。

- `ingest(ctx, order) -> IngestOutcome`：在呼叫方的命令交易內進件一張訂單（見 `ingest`）。
- `ingest_payload(order, source, **extra)`：`channels.ingest_order` 的 `payload`，只放識別用的鍵
  `{source, channel_account_id, external_order_id, raw_digest}`（匯入另帶 `batch_id`、`seq`），
  供收據比對；`raw_digest` 一律由內容重算。
- `run_ingest(engine, settings, *, company_id, order, source, key, ...)`：以系統身分執行
  `channels.ingest_order`（handler 是內含已解析訂單的閉包），回傳 `(SystemResult, IngestOutcome |
  None)`；重送同一把 key 時是收據的結果，`IngestOutcome` 為 None。
- `get_order(db, workspace_id, channel_order_id) -> ChannelOrderRow`：找不到或屬於別家公司 404
  `record_missing`。
- `find_by_external(db, workspace_id, channel_account_id, external_order_id) -> ChannelOrderRow |
  None`：平台訂單編號原樣比對（權威鍵，不改大小寫）。
- `register_after_ingest(fn)`：進件與重新比對處理完之後要呼叫的函式（Task 11）。
"""

import uuid
from typing import Any, Literal

from sqlalchemy import Engine, select
from sqlmodel import Session

from src.config.settings import Settings
from src.core.problem import Problem
from src.modules.channels.entity import ChannelOrderRow
from src.modules.channels.ingest import (
    INGEST,
    IngestOutcome,
    ingest,
    register_after_ingest,
    unregister_after_ingest,
)
from src.modules.channels.unified import UnifiedOrder, raw_digest
from src.platform import pipeline
from src.platform.context import CommandContext
from src.platform.records import parse_id

IngestSource = Literal["import", "inbound", "poll", "test"]

__all__ = [
    "IngestOutcome",
    "find_by_external",
    "get_order",
    "ingest",
    "ingest_payload",
    "register_after_ingest",
    "run_ingest",
    "unregister_after_ingest",
]


def get_order(db: Session, workspace_id: uuid.UUID, channel_order_id: object) -> ChannelOrderRow:
    parsed = parse_id(channel_order_id)
    row = (
        db.get(ChannelOrderRow, {"workspace_id": workspace_id, "id": parsed})
        if parsed is not None
        else None
    )
    if row is None:
        raise Problem(404, "record_missing", "找不到這張平台訂單")
    return row


def find_by_external(
    db: Session, workspace_id: uuid.UUID, channel_account_id: uuid.UUID, external_order_id: str
) -> ChannelOrderRow | None:
    return db.execute(
        select(ChannelOrderRow).where(
            ChannelOrderRow.workspace_id == workspace_id,
            ChannelOrderRow.channel_account_id == channel_account_id,
            ChannelOrderRow.external_order_id == external_order_id,
        )
    ).scalar_one_or_none()


def ingest_payload(order: UnifiedOrder, source: IngestSource, **extra: Any) -> dict[str, Any]:
    return {
        "source": source,
        "channel_account_id": order.source.channel_account_id,
        "external_order_id": order.source.external_order_id,
        "raw_digest": raw_digest(order),
        **extra,
    }


def run_ingest(
    engine: Engine,
    settings: Settings,
    *,
    company_id: uuid.UUID,
    order: UnifiedOrder,
    source: IngestSource,
    key: str,
    on_behalf_of_account_id: uuid.UUID | None = None,
    extra: dict[str, Any] | None = None,
) -> tuple[pipeline.SystemResult, IngestOutcome | None]:
    outcome: list[IngestOutcome] = []

    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        result = ingest(ctx, order)
        outcome.append(result)
        return str(result.channel_order_id)

    result = pipeline.run_system(
        engine,
        settings,
        company_id=company_id,
        action=INGEST,
        handler=handler,
        payload=ingest_payload(order, source, **(extra or {})),
        key=key,
        on_behalf_of_account_id=on_behalf_of_account_id,
    )
    return result, (outcome[-1] if outcome else None)
