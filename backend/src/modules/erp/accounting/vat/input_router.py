"""進項憑證的 HTTP 路由（`/api/v1/accounting/input-docs`），只在正式模式掛上（模組 `accounting`）。

- `GET /input-docs?vat_period=&status=&missing=`（`vat:read`）→ `{vat_period, period_label, columns,
  items:[{id, status, status_label, row_version, actions, cells, …}], missing_receipts,
  missing_receipts_explanation, create_actions}`。`vat_period` 預設今天所屬的期別；`status` 是
  `active`／`voided`（不給時兩種都列）；`missing=false` 時不列沒有發票的進貨單。
- `POST /input-docs`（`input_doc.create`）、`PATCH /input-docs/{id}`（`input_doc.update`，需要
  `If-Match-Record`）、`POST /input-docs/{id}/void {reason}`（`input_doc.void`，需要
  `If-Match-Record`），都要 `accounting:write`。
"""

from typing import Any

from fastapi import APIRouter, Depends

from src.core.problem import Problem
from src.modules.erp.accounting.vat import input_docs, periods
from src.modules.erp.common import master
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MODULE = "accounting"
READ = "vat:read"
WRITE = "accounting:write"
PREFIX = input_docs.PREFIX

commands.register_production(
    MODULE,
    Command(f"{PREFIX}.create", WRITE, "create", label="新增進項憑證"),
    Command(f"{PREFIX}.update", WRITE, "update", label="修改進項憑證"),
    Command(f"{PREFIX}.void", WRITE, "transition", label="作廢進項憑證"),
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read(READ))


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


@router.get("/input-docs", dependencies=[Gate])
def list_input_docs(
    ctx: CommandContext = Read,
    vat_period: str | None = None,
    status: str | None = None,
    missing: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    period = None
    if vat_period not in (None, ""):
        period = periods.parse(vat_period, input_docs.cycle_of(ctx.db, company_id))
        if period is None:
            raise _query_invalid()
    if status not in (None, "") and status not in input_docs.STATUS_LABELS:
        raise _query_invalid()
    if missing not in (None, "", "true", "false"):
        raise _query_invalid()
    return input_docs.list_out(ctx, period, status or None, missing != "false")


master.add_command(
    router,
    "/input-docs",
    method="POST",
    action=f"{PREFIX}.create",
    module=MODULE,
    fn=input_docs.create_command,
    versioned=False,
)
master.add_command(
    router,
    "/input-docs/{rid}",
    method="PATCH",
    action=f"{PREFIX}.update",
    module=MODULE,
    fn=input_docs.update_command,
    versioned=True,
)
master.add_command(
    router,
    "/input-docs/{rid}/void",
    method="POST",
    action=f"{PREFIX}.void",
    module=MODULE,
    fn=input_docs.void_command,
    versioned=True,
)
