"""成本結算與庫存報表的 HTTP（子專案 2 §5.6、§5.7），只在正式模式掛上（模組 `inventory`）。

成本（讀取需 `cost:read`）：
- `GET /api/v1/costing/periods` → 開帳日所在月份到本月，依月份由舊到新
  `[{yyyymm, status: open|closed|not_applicable, status_label, closed_at, closed_by}]`
  （`closed_by` 是姓名）
- `GET …/periods/{yyyymm}/checks` → `{drafts: [{doc_kind, label, count}],
  negative: [{item_id, item_name, warehouse_name, on_hand}], preconditions: [{code, message}]}`
- `GET …/periods/{yyyymm}/preview` → `{items: [{item_id, code, name, open_qty, open_value,
  in_valued_qty, in_valued_value, in_avg_qty, in_avg_value, avg_unit_cost, out_qty, out_value,
  end_qty, end_value, warning: {code, label} | null}]}`
  （金額為分、不寫入；`avg_unit_cost` 是分的數字字串；`warning` 見 `common.notices`）
- `GET …/periods/{yyyymm}/items/{item_id}` → `{moves: [{doc_kind, doc_id, doc_no, doc_date,
  move_kind, qty, value_minor}]}`（`value_minor` 是存貨金額增減；調撥為 null）
- `POST …/periods/{yyyymm}/close {acknowledge_drafts}`（`cost.close`）、`…/reopen {}`
  （`cost.reopen`），權限 `cost:close`
- `GET /api/v1/costing/estimates?item_ids=a,b` → `{estimates: {<id>: {unit_cost_minor, source}}}`

報表（讀取需 `inventory:read`；`format=xlsx` 下載試算表）：
- `GET /api/v1/inventory/ledger?item_id=&warehouse_id=&item_type=&from=&to=&format=json|xlsx`
  （`item_id` 與 `item_type` 至少一個）→ `{rows, opening_qty, item, from, to}`
- `GET /api/v1/inventory/stock-status?format=json|xlsx`
- `GET /api/v1/inventory/slow-moving?days=90`
"""

import re
import uuid
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import text

from src.core import clock
from src.core.problem import Problem
from src.core.twd import decimal_context, round_half_up
from src.modules.erp.common import docs, master, notices, routes
from src.modules.erp.common.qty import format_qty
from src.modules.erp.common.visibility import can_see_cost
from src.modules.erp.costing import api, close, compute, reports
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.bundles import STOCKED_TYPES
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
from src.platform.records import parse_id

MODULE = "inventory"
IDS_MAX = 200
DAYS_MAX = 3650

commands.register_production(
    MODULE,
    Command("cost.close", "cost:close", "transition", label="成本結算"),
    Command("cost.reopen", "cost:close", "transition", label="重新開啟成本月份"),
)

router = APIRouter(prefix="/api/v1/costing")
reports_router = APIRouter(prefix="/api/v1/inventory")
Gate = Depends(commands.available(MODULE))
CostRead = Depends(company_read("cost:read"))
StockRead = Depends(company_read("inventory:read"))


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _month(ctx: CommandContext, yyyymm: str) -> str:
    master.require_module(ctx, MODULE)
    return compute.parse_month(yyyymm)


# --- 成本月份 -----------------------------------------------------------------------------


@router.get("/periods", dependencies=[Gate])
def list_periods(ctx: CommandContext = CostRead) -> list[dict[str, Any]]:
    master.require_module(ctx, MODULE)
    company = ctx.require_workspace()
    first = api.opening_month(ctx.db, company.id)
    now = compute.month_of(dl.today(ctx))
    rows = {
        r[0]: r
        for r in ctx.db.execute(
            text(
                "SELECT p.yyyymm, p.status, p.closed_at, a.display_name FROM cst_period p "
                "LEFT JOIN account a ON a.id = p.closed_by WHERE p.workspace_id = :c"
            ),
            {"c": company.id},
        ).all()
    }
    months: list[str] = []
    m = first
    while m <= now:
        months.append(m)
        m = compute.next_month(m)
    out = []
    for m in months:
        row = rows.get(m)
        closed = row is not None and row[1] == api.CLOSED
        status = api.CLOSED if closed else api.OPEN
        out.append(
            {
                "yyyymm": m,
                "status": status,
                "status_label": api.STATUS_LABELS[status],
                "closed_at": clock.iso(row[2]) if closed and row is not None else None,
                "closed_by": row[3] if closed and row is not None else None,
            }
        )
    return out


@router.get("/periods/{yyyymm}/checks", dependencies=[Gate])
def read_checks(yyyymm: str, ctx: CommandContext = CostRead) -> dict[str, Any]:
    month = _month(ctx, yyyymm)
    return close.checks(ctx.db, ctx.require_workspace().id, month, dl.today(ctx))


@router.get("/periods/{yyyymm}/preview", dependencies=[Gate])
def read_preview(yyyymm: str, ctx: CommandContext = CostRead) -> dict[str, Any]:
    month = _month(ctx, yyyymm)
    result = compute.compute(ctx.db, ctx.require_workspace().id, month)
    items = sorted(result.items.values(), key=lambda c: (c.code, str(c.item_id)))
    return {
        "items": [
            {
                "item_id": str(c.item_id),
                "code": c.code,
                "name": c.name,
                "item_type": c.item_type,
                "open_qty": format_qty(c.open_qty),
                "open_value": c.open_value,
                "in_valued_qty": format_qty(c.in_valued_qty),
                "in_valued_value": c.in_valued_value,
                "in_avg_qty": format_qty(c.in_avg_qty),
                "in_avg_value": c.in_avg_value,
                "avg_unit_cost": compute.fmt_avg(c.avg),
                "out_qty": format_qty(c.out_qty),
                "out_value": c.out_value,
                "end_qty": format_qty(c.end_qty),
                "end_value": c.end_value,
                "warning": notices.warning(c.warning) if c.warning else None,
            }
            for c in items
        ]
    }


@router.get("/periods/{yyyymm}/items/{item_id}", dependencies=[Gate])
def read_item_moves(yyyymm: str, item_id: str, ctx: CommandContext = CostRead) -> dict[str, Any]:
    month = _month(ctx, yyyymm)
    company = ctx.require_workspace()
    item = dl.any_item(ctx, item_id)
    start, end = docs.month_range(month)
    closed = api.is_closed(ctx.db, company.id, month)
    avg = None
    residual: tuple[int, int] | None = None
    if not closed:
        result = compute.compute(ctx.db, company.id, month, [item.id])
        cost = result.items.get(item.id)
        avg = cost.avg if cost is not None else Decimal(0)
        residual = cost.residual if cost is not None else None
    rows = ctx.db.execute(
        text(
            "SELECT id, doc_kind, doc_id, doc_date, move_kind, qty, inflow_value_minor, cost_minor "
            "FROM inv_move WHERE workspace_id = :c AND item_id = :i "
            "AND doc_date >= :s AND doc_date < :e ORDER BY doc_date, id"
        ),
        {"c": company.id, "i": item.id, "s": start, "e": end},
    ).all()
    numbers = reports.doc_numbers(ctx, company.id, {(r[1], r[2]) for r in rows})
    moves = []
    for move_id, kind, doc_id, day, move_kind, qty, inflow, cost_minor in rows:
        q = Decimal(qty)
        value: int | None = None
        if move_kind in compute.VALUED:
            value = int(inflow) if inflow is not None else 0
        elif move_kind in compute.AVG_COSTED:
            if closed:
                cost_value = int(cost_minor) if cost_minor is not None else None
            else:
                cost_value = _move_cost(q, avg or Decimal(0))
                if residual is not None and residual[0] == move_id:
                    cost_value += residual[1]
            if cost_value is not None:
                value = cost_value if q > 0 else -cost_value
        moves.append(
            {
                "doc_kind": kind,
                "doc_id": str(doc_id),
                "doc_no": numbers.get((kind, doc_id)),
                "doc_date": day.isoformat(),
                "move_kind": move_kind,
                "qty": format_qty(q),
                "value_minor": value,
            }
        )
    return {"moves": moves}


def _move_cost(qty: Decimal, avg: Decimal) -> int:
    with decimal_context():
        return round_half_up(abs(qty) * avg)


def _period_mutation(
    request: Request, raw: bytes, pipeline: CommandPipeline, action: str, fn: Any, yyyymm: str
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        master.require_module(ctx, MODULE)
        return fn(ctx, body, yyyymm)

    return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)


@router.post("/periods/{yyyymm}/close")
def close_period(
    yyyymm: str,
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return _period_mutation(request, raw, pipeline, "cost.close", close.close, yyyymm)


@router.post("/periods/{yyyymm}/reopen")
def reopen_period(
    yyyymm: str,
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    return _period_mutation(request, raw, pipeline, "cost.reopen", close.reopen, yyyymm)


# --- 暫估成本 -----------------------------------------------------------------------------


def _ids(value: str | None) -> list[uuid.UUID]:
    if value is None or value == "":
        return []
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if len(parts) > IDS_MAX:
        raise _query_invalid()
    out: list[uuid.UUID] = []
    for p in parts:
        parsed = parse_id(p)
        if parsed is None:
            raise _query_invalid()
        out.append(parsed)
    return out


@router.get("/estimates", dependencies=[Gate])
def read_estimates(ctx: CommandContext = CostRead, item_ids: str | None = None) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    got = api.estimates(ctx.db, ctx.require_workspace().id, _ids(item_ids))
    return {"estimates": {str(k): v for k, v in got.items()}}


# --- 報表 -------------------------------------------------------------------------------

_FORMAT_RE = re.compile(r"json|xlsx", re.ASCII)


def _format(value: str | None) -> str:
    if value is None or value == "":
        return "json"
    if _FORMAT_RE.fullmatch(value) is None:
        raise _query_invalid()
    return value


def _date(value: str | None) -> date | None:
    if value is None or value == "":
        return None
    return routes.parse_date(value, "query_invalid", "查詢條件不正確")


def _download(content: bytes, ascii_name: str, name: str) -> Response:
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"
    return Response(
        content, media_type=reports.XLSX_MEDIA_TYPE, headers={"Content-Disposition": disposition}
    )


@reports_router.get("/ledger", dependencies=[Gate], response_model=None)
def read_ledger(
    ctx: CommandContext = StockRead,
    item_id: str | None = None,
    warehouse_id: str | None = None,
    item_type: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    format: str | None = None,
) -> dict[str, Any] | Response:
    master.require_module(ctx, MODULE)
    kind = _format(format)
    item = parse_id(item_id) if item_id else None
    house = parse_id(warehouse_id) if warehouse_id else None
    if (item_id and item is None) or (warehouse_id and house is None):
        raise _query_invalid()
    if item_type is not None and item_type != "" and item_type not in STOCKED_TYPES:
        raise _query_invalid()
    if item is None and not item_type:
        raise Problem(422, "query_invalid", "請選擇商品或商品種類")
    data = reports.ledger(
        ctx,
        item_id=item,
        warehouse_id=house,
        item_type=item_type or None,
        start=_date(from_),
        end=_date(to),
    )
    if kind == "xlsx":
        content = reports.ledger_xlsx(data, with_cost=can_see_cost(ctx))
        return _download(content, "inventory-ledger.xlsx", "存貨明細帳.xlsx")
    return data


@reports_router.get("/stock-status", dependencies=[Gate], response_model=None)
def read_stock_status(
    ctx: CommandContext = StockRead, format: str | None = None
) -> dict[str, Any] | Response:
    master.require_module(ctx, MODULE)
    kind = _format(format)
    data = reports.stock_status(ctx)
    if kind == "xlsx":
        content = reports.stock_status_xlsx(data, with_cost=can_see_cost(ctx))
        return _download(content, "stock-status.xlsx", "庫存現況.xlsx")
    return data


_DAYS_RE = re.compile(r"[0-9]{1,4}", re.ASCII)


@reports_router.get("/slow-moving", dependencies=[Gate])
def read_slow_moving(ctx: CommandContext = StockRead, days: str | None = None) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    n = 90
    if days is not None and days != "":
        if _DAYS_RE.fullmatch(days) is None or not 1 <= int(days) <= DAYS_MAX:
            raise _query_invalid()
        n = int(days)
    return reports.slow_moving(ctx, n)
