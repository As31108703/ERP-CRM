"""作廢時的沖銷事件：進銷存各單據共用。

找到單據最近一筆「不是沖銷」的原事件，交給呼叫端的 `negate` 把金額、數量取負，
再寫一筆 `reversal: true`、`reverses_event_id` 指向原事件的同型別事件。
各單據的事件內容不同，取負的欄位由呼叫端決定；查原事件與送出事件的規則全部相同。
"""

from collections.abc import Callable
from typing import Any

from sqlalchemy import select

from src.modules.erp.common import docs
from src.modules.erp.inventory import doc_lines as dl
from src.platform import events
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow


def emit_reversal(
    ctx: CommandContext,
    doc: Any,
    event_type: str,
    negate: Callable[[dict[str, Any]], None],
    *,
    doc_kind: str | None = None,
) -> int | None:
    """沒有原事件回傳 None。`negate` 就地修改複製出來的 payload（不必設 `reversal`）。"""
    company = ctx.require_workspace()
    original = ctx.db.execute(
        select(BusinessEventRow)
        .where(BusinessEventRow.company_id == company.id)
        .where(BusinessEventRow.event_type == event_type)
        .where(BusinessEventRow.doc_kind == (doc_kind or docs.table_of(doc).kind))
        .where(BusinessEventRow.doc_id == doc.id)
        .where(BusinessEventRow.reverses_event_id.is_(None))  # type: ignore[union-attr]
        .order_by(BusinessEventRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()
    if original is None:
        return None
    payload = dict(original.payload)
    negate(payload)
    payload["reversal"] = True
    return events.emit(
        ctx,
        event_type,
        dl.doc_ref(doc),
        payload,
        reverses_event_id=original.id,
        occurred_on=doc.doc_date,
    )
