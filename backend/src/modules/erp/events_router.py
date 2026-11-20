"""事件紀錄與發票請求的唯讀 API（子專案 2 §5.11、§5.12），只在正式模式掛上。

- `GET /api/v1/erp/events?event_type=&doc_kind=&cursor=&limit=`（`cost:read`）：依 `seq` 新到舊，
  `cursor` 是上一頁最後一筆的 `seq`；→ `{items: [{id, seq, event_type, occurred_on, doc_kind,
  doc_id, doc_no, reverses_event_id, actor_kind, actor_account_id, payload, created_at}],
  next_cursor}`
- `GET /api/v1/erp/invoice-requests?status=&cursor=&limit=`（`sales:read`，需要啟用 sales 模組）
  → `{items: [...], next_cursor}`，依建立順序；`cursor` 是上一頁最後一筆的 id，`limit` 預設 50、
  最多 200（裁定 R-32）
"""

import re
from typing import Any

from fastapi import APIRouter, Depends
from sqlmodel import select

from src.core import clock
from src.core.problem import ensure
from src.modules.erp import invoice_requests
from src.modules.erp.common.routes import _limit, _query_invalid
from src.platform import commands
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow
from src.platform.pipeline import company_read

router = APIRouter(prefix="/api/v1/erp")

_CURSOR_RE = re.compile(r"[0-9]{1,18}", re.ASCII)
_TEXT_MAX = 100


def _event_out(row: BusinessEventRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "seq": row.seq,
        "event_type": row.event_type,
        "occurred_on": row.occurred_on.isoformat(),
        "doc_kind": row.doc_kind,
        "doc_id": str(row.doc_id) if row.doc_id is not None else None,
        "doc_no": row.doc_no,
        "reverses_event_id": row.reverses_event_id,
        "actor_kind": row.actor_kind,
        "actor_account_id": (
            str(row.actor_account_id) if row.actor_account_id is not None else None
        ),
        "payload": row.payload,
        "created_at": clock.iso(row.created_at),
    }


def _text_filter(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    if len(value) > _TEXT_MAX:
        raise _query_invalid()
    return value


@router.get("/events")
def list_events(
    ctx: CommandContext = Depends(company_read("cost:read")),
    event_type: str | None = None,
    doc_kind: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    company = ctx.require_workspace()
    n = _limit(limit)
    stmt = select(BusinessEventRow).where(BusinessEventRow.company_id == company.id)
    if (kind := _text_filter(event_type)) is not None:
        stmt = stmt.where(BusinessEventRow.event_type == kind)
    if (doc := _text_filter(doc_kind)) is not None:
        stmt = stmt.where(BusinessEventRow.doc_kind == doc)
    if cursor:
        if _CURSOR_RE.fullmatch(cursor) is None:
            raise _query_invalid()
        stmt = stmt.where(BusinessEventRow.seq < int(cursor))  # type: ignore[operator]
    stmt = stmt.order_by(BusinessEventRow.seq.desc()).limit(n + 1)  # type: ignore[attr-defined]
    rows = list(ctx.db.exec(stmt).all())
    more = len(rows) > n
    rows = rows[:n]
    return {
        "items": [_event_out(r) for r in rows],
        "next_cursor": str(rows[-1].seq) if more else None,
    }


@router.get("/invoice-requests", dependencies=[Depends(commands.available("sales"))])
def list_invoice_requests(
    ctx: CommandContext = Depends(company_read("sales:read")),
    status: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    company = ctx.require_workspace()
    ensure("sales" in company.modules, 403, "module_disabled", "模組未啟用")
    if status is not None and status != "" and status not in invoice_requests.STATUSES:
        raise _query_invalid()
    n = _limit(limit)
    after: int | None = None
    if cursor:
        if _CURSOR_RE.fullmatch(cursor) is None:
            raise _query_invalid()
        after = int(cursor)
    rows, next_id = invoice_requests.list_page(
        ctx.db, company.id, status=status or None, after_id=after, limit=n
    )
    return {
        "items": [invoice_requests.out(ctx, r) for r in invoice_requests.prefetched(ctx, rows)],
        "next_cursor": str(next_id) if next_id is not None else None,
    }
