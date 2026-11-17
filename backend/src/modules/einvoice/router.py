"""電子發票的 HTTP（只在正式模式掛上；讀取 `einvoice:read`，需要啟用 einvoice 模組）。

- `GET /api/v1/einvoice/requests/{request_id}/status` → `InvoiceStatusView | null`
- `GET /api/v1/einvoice/by-source?source_kind=&source_id=` → `{items: [InvoiceStatusView]}`

`InvoiceStatusView` 的形狀：`{invoice_id, number, status, status_label, issued_on}`。
"""

import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends

from src.core.problem import Problem, ensure
from src.modules.einvoice import api
from src.platform import commands
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MODULE = "einvoice"
READ = "einvoice:read"
_REQUEST_ID_RE = re.compile(r"[0-9]{1,18}", re.ASCII)
_SOURCE_KIND_MAX = 40

router = APIRouter(prefix="/api/v1/einvoice", dependencies=[Depends(commands.available(MODULE))])


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _company(ctx: CommandContext) -> uuid.UUID:
    company = ctx.require_workspace()
    ensure(MODULE in company.modules, 403, "module_disabled", "模組未啟用")
    return company.id


def view_out(view: api.InvoiceStatusView) -> dict[str, Any]:
    return {
        "invoice_id": str(view.invoice_id) if view.invoice_id is not None else None,
        "number": view.number,
        "status": view.status,
        "status_label": view.status_label,
        "issued_on": view.issued_on.isoformat() if view.issued_on is not None else None,
    }


@router.get("/requests/{request_id}/status")
def request_status(
    request_id: str, ctx: CommandContext = Depends(company_read(READ))
) -> dict[str, Any] | None:
    company_id = _company(ctx)
    if _REQUEST_ID_RE.fullmatch(request_id) is None:
        raise _query_invalid()
    view = api.status_for(ctx.db, company_id, int(request_id))
    return view_out(view) if view is not None else None


@router.get("/by-source")
def by_source(
    source_kind: str | None = None,
    source_id: str | None = None,
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    company_id = _company(ctx)
    if not source_kind or len(source_kind) > _SOURCE_KIND_MAX or not source_id:
        raise _query_invalid()
    try:
        source = uuid.UUID(source_id)
    except ValueError:
        raise _query_invalid() from None
    views = api.by_source(ctx.db, company_id, source_kind, source)
    return {"items": [view_out(v) for v in views]}
