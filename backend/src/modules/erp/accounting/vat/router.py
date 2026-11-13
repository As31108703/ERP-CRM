"""營業稅的 HTTP 路由，只在正式模式掛上（模組 `accounting`）。

讀取（`vat:read`）：
- `GET /api/v1/accounting/vat-periods` → 陣列 `[{period, period_label, status, status_label,
  due_date, days_left}]`（新的在前，`vat_periods.list_out`）；
- `GET /api/v1/accounting/vat-periods/{period}` → 上面的欄位加上 `steps`、`notices`、`tables`、
  `differences`、`files`、`needs_carry_forward_in`、`actions`、`result`（`vat_periods.detail_out`）；
  格式不對或早於公司第一期 404 `record_missing`；
- `GET /api/v1/accounting/vat/input-import?vat_period=` → `{vat_period, sections}`
  （`input_import.check_out`；`vat_period` 預設今天所屬的期別）。

寫入（沒有 `If-Match-Record`，動詞是路徑的最後一段）：
- `POST /vat-periods/{period}/prepare {carry_forward_in?}`（`vat_period.prepare`，`vat:prepare`）；
- `POST /vat/input-import/rows/{row_id}/link_receipt {receipt_id}`（`input_doc.link_receipt`）、
  `POST …/rows/{row_id}/reject {reason}`（`input_doc.reject`），都要 `vat:prepare`。
"""

from typing import Any

from fastapi import APIRouter, Depends, Request

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.vat import input_docs, input_import, periods, vat_periods
from src.modules.erp.common import master
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

MODULE = "accounting"
READ = "vat:read"
PREPARE_PERMISSION = "vat:prepare"

commands.register_production(
    MODULE,
    Command(vat_periods.PREPARE, PREPARE_PERMISSION, "transition", label="營業稅準備完成"),
    Command(
        input_import.LINK_RECEIPT, PREPARE_PERMISSION, "transition", label="進項發票連到進貨單"
    ),
    Command(input_import.REJECT, PREPARE_PERMISSION, "transition", label="不是我們的發票"),
)

router = APIRouter(prefix="/api/v1/accounting")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read(READ))


def _add(path: str, verb: str, action: str, fn: Any) -> None:
    def endpoint(
        key: str,
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            master.require_module(ctx, MODULE)
            return fn(ctx, body, key)

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(f"{path}/{{key}}/{verb}", endpoint, methods=["POST"], name=action)


_add("/vat-periods", "prepare", vat_periods.PREPARE, vat_periods.prepare)
_add("/vat/input-import/rows", "link_receipt", input_import.LINK_RECEIPT, input_import.link_receipt)
_add("/vat/input-import/rows", "reject", input_import.REJECT, input_import.reject)


@router.get("/vat-periods", dependencies=[Gate])
def list_vat_periods(ctx: CommandContext = Read) -> list[dict[str, Any]]:
    master.require_module(ctx, MODULE)
    return vat_periods.list_out(ctx)


@router.get("/vat-periods/{period}", dependencies=[Gate])
def read_vat_period(period: str, ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    return vat_periods.detail_out(ctx, vat_periods.resolve(ctx.db, company_id, period))


@router.get("/vat/input-import", dependencies=[Gate])
def read_input_import(ctx: CommandContext = Read, vat_period: str | None = None) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company_id = ctx.require_workspace().id
    cycle = input_docs.cycle_of(ctx.db, company_id)
    if vat_period in (None, ""):
        today = clock.utcnow().astimezone(clock.TAIPEI).date()
        period = periods.period_of(today, cycle)
    else:
        found = periods.parse(vat_period, cycle)
        if found is None:
            raise Problem(422, "query_invalid", "查詢條件不正確")
        period = found
    return input_import.check_out(ctx, period)
