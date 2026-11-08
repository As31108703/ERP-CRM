"""成本結算與庫存報表的 HTTP（子專案 2 §5.6、§5.7），只在正式模式掛上（模組 `inventory`）。

成本（讀取需 `cost:read`）：
- `GET /api/v1/costing/periods` → 開帳日所在月份到本月，依月份由舊到新
  `[{yyyymm, status: open|closed|not_applicable, status_label, closed_at, closed_by}]`
  （`closed_by` 是姓名）
- `GET …/periods/{yyyymm}/checks` → `{drafts: [{doc_kind, label, count}],
  negative: [{item_id, item_name, warehouse_name, on_hand}], preconditions: [{code, message}]}`；
  啟用製造時另有 `manufacturing: {enabled, conversion_defaults: {labor_minor, overhead_minor} |
  null, wip_open: [{work_order_id, doc_no, item_name}], subcontract_fee_missing: [{fg_receipt_id,
  doc_no, work_order_no}]}`
- `GET …/periods/{yyyymm}/preview?labor_minor=&overhead_minor=` → `{items: [{item_id, code, name,
  open_qty, open_value, in_valued_qty, in_valued_value, in_avg_qty, in_avg_value, avg_unit_cost,
  out_qty, out_value, end_qty, end_value, warning: {code, label} | null}], work_orders:
  [{work_order_id, doc_no, item_id, item_name, open, in, out, loss_minor, end, fg_qty, hours,
  notice}], allocation: {basis: hours|material|null, notice}}`（金額為分、不寫入；`open`、`in`、
  `out`、`end` 是 `{material, labor, overhead, subcontract}`；`avg_unit_cost` 是分的數字字串；
  `warning` 見 `common.notices`；`notice` 是轉為生產損失的說明）。工費省略時為 0。
- `GET …/periods/{yyyymm}/items/{item_id}?labor_minor=&overhead_minor=` → `{moves: [{doc_kind,
  doc_id, doc_no, doc_date, move_kind, qty, value_minor}]}`（`value_minor` 是存貨金額增減；調撥、
  發料到協力廠為 null）
- `GET …/periods/{yyyymm}/work-orders/{id}?labor_minor=&overhead_minor=` → `{moves: [{doc_kind,
  doc_id, doc_no, doc_date, label, qty, value_minor}]}`：組成工單成本的每一筆（上月結轉、領料與
  退料、分攤的人工與製造費用、委外加工費、完工轉出、生產損失）；`value_minor` 是在製品金額的
  增減。已結算的月份取自結算結果，未結算的月份即時試算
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
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select, text

from src.core import clock
from src.core.problem import Problem
from src.core.twd import decimal_context, round_half_up
from src.modules.erp.common import docs, master, notices, routes
from src.modules.erp.common.qty import format_qty
from src.modules.erp.common.visibility import can_see_cost
from src.modules.erp.costing import api, close, compute, reports, wo_cost
from src.modules.erp.costing.entity import WoCostRow
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.bundles import STOCKED_TYPES
from src.modules.erp.manufacturing import subcontract
from src.modules.erp.manufacturing.wo_entity import FgReceiptRow, WorkOrderRow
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
_MINOR_RE = re.compile(r"[0-9]{1,16}", re.ASCII)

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


def _manufacturing(ctx: CommandContext) -> bool:
    return close.MANUFACTURING in ctx.require_workspace().modules


def _conversion(
    ctx: CommandContext, labor_minor: str | None, overhead_minor: str | None
) -> tuple[int, int]:
    """試算用的工費（分）：省略為 0；不是 0 以上的整數時 422 `query_invalid`。"""
    values: dict[str, object] = {}
    for key, raw in (("labor_minor", labor_minor), ("overhead_minor", overhead_minor)):
        if raw is None or raw == "":
            values[key] = 0
            continue
        if _MINOR_RE.fullmatch(raw) is None:
            raise _query_invalid()
        values[key] = int(raw)
    return close.conversion(_manufacturing(ctx), values)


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
    return close.checks(
        ctx.db,
        ctx.require_workspace().id,
        month,
        dl.today(ctx),
        manufacturing=_manufacturing(ctx),
    )


@router.get("/periods/{yyyymm}/preview", dependencies=[Gate])
def read_preview(
    yyyymm: str,
    ctx: CommandContext = CostRead,
    labor_minor: str | None = None,
    overhead_minor: str | None = None,
) -> dict[str, Any]:
    month = _month(ctx, yyyymm)
    labor, overhead = _conversion(ctx, labor_minor, overhead_minor)
    result = compute.compute(
        ctx.db, ctx.require_workspace().id, month, labor_minor=labor, overhead_minor=overhead
    )
    allocation = result.production.allocation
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
        ],
        "work_orders": [_wo_out(o) for o in result.production.orders],
        "allocation": {"basis": allocation.basis, "notice": allocation.notice},
    }


def _wo_out(order: wo_cost.WoResult) -> dict[str, Any]:
    wo = order.input
    return {
        "work_order_id": str(wo.id),
        "doc_no": wo.doc_no,
        "item_id": str(wo.item_id),
        "item_name": wo.item_name,
        "open": dict(wo.open),
        "in": dict(order.in_),
        "out": dict(order.out),
        "loss_minor": order.loss,
        "end": dict(order.end),
        "fg_qty": format_qty(wo.fg_qty),
        "hours": format_qty(wo.hours),
        "notice": order.notice,
    }


@router.get("/periods/{yyyymm}/items/{item_id}", dependencies=[Gate])
def read_item_moves(
    yyyymm: str,
    item_id: str,
    ctx: CommandContext = CostRead,
    labor_minor: str | None = None,
    overhead_minor: str | None = None,
) -> dict[str, Any]:
    month = _month(ctx, yyyymm)
    company = ctx.require_workspace()
    item = dl.any_item(ctx, item_id)
    labor, overhead = _conversion(ctx, labor_minor, overhead_minor)
    start, end = docs.month_range(month)
    closed = api.is_closed(ctx.db, company.id, month)
    avg = None
    residual: tuple[int, int] | None = None
    produced: dict[uuid.UUID, int] = {}
    if not closed:
        result = compute.compute(
            ctx.db, company.id, month, [item.id], labor_minor=labor, overhead_minor=overhead
        )
        cost = result.items.get(item.id)
        avg = cost.avg if cost is not None else Decimal(0)
        residual = cost.residual if cost is not None else None
        produced = result.production.receipt_costs()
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
        elif move_kind in compute.PRODUCED:
            if closed:
                value = int(cost_minor) if cost_minor is not None else None
            else:
                # 作廢的完工入庫單（不在已過帳的入庫成本中）原異動與反向異動都是 0
                value = produced.get(doc_id, 0) if q > 0 else 0
            if value is not None and q < 0:
                value = -value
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


WO_OPEN_LABEL = "上月結轉在製"
WO_LABELS = {
    "issue": "領料",
    "material_return": "退料",
    "labor": "分攤直接人工",
    "overhead": "分攤製造費用",
    "subcontract": "委外加工費",
    "out": "完工轉出",
    "loss": "轉為生產損失",
}


@dataclass
class _WoParts:
    open: int = 0
    labor: int = 0
    overhead: int = 0
    loss: int = 0
    # 完工入庫單 → 入庫成本
    receipts: dict[uuid.UUID, int] = field(default_factory=dict)
    # 未結算：材料的平均成本與期末尾差（異動 id → 加到成本的金額）
    avgs: dict[uuid.UUID, Decimal] = field(default_factory=dict)
    residuals: dict[int, int] = field(default_factory=dict)


def _closed_parts(
    ctx: CommandContext, company_id: uuid.UUID, month: str, wo_id: uuid.UUID
) -> _WoParts:
    row = ctx.db.get(
        WoCostRow, {"workspace_id": company_id, "yyyymm": month, "work_order_id": wo_id}
    )
    if row is None:
        return _WoParts()
    opening = row.open_material + row.open_labor + row.open_overhead + row.open_subcontract
    return _WoParts(open=opening, labor=row.in_labor, overhead=row.in_overhead, loss=row.loss_minor)


def _open_parts(
    ctx: CommandContext, company_id: uuid.UUID, month: str, wo_id: uuid.UUID, conv: tuple[int, int]
) -> _WoParts:
    result = compute.compute(ctx.db, company_id, month, labor_minor=conv[0], overhead_minor=conv[1])
    parts = _WoParts(
        avgs=result.avg_map(),
        residuals=dict(c.residual for c in result.items.values() if c.residual is not None),
    )
    order = result.production.order(wo_id)
    if order is not None:
        parts.open = wo_cost.total(order.input.open)
        parts.labor = order.in_["labor"]
        parts.overhead = order.in_["overhead"]
        parts.loss = order.loss
        parts.receipts = {rid: wo_cost.total(cols) for rid, cols in order.receipt_out.items()}
    return parts


@router.get("/periods/{yyyymm}/work-orders/{wo_id}", dependencies=[Gate])
def read_work_order_cost(
    yyyymm: str,
    wo_id: str,
    ctx: CommandContext = CostRead,
    labor_minor: str | None = None,
    overhead_minor: str | None = None,
) -> dict[str, Any]:
    month = _month(ctx, yyyymm)
    company = ctx.require_workspace()
    wo = docs.load(ctx, WorkOrderRow, wo_id)
    conv = _conversion(ctx, labor_minor, overhead_minor)
    start, end = docs.month_range(month)
    closed = api.is_closed(ctx.db, company.id, month)
    if closed:
        parts = _closed_parts(ctx, company.id, month, wo.id)
    else:
        parts = _open_parts(ctx, company.id, month, wo.id, conv)
    kinds = ", ".join(f"'{k}'" for k in wo_cost.MATERIAL_KINDS)
    materials = ctx.db.execute(
        text(
            "SELECT m.id, m.doc_kind, m.doc_id, m.doc_date, m.move_kind, m.qty, m.cost_minor, "
            f"m.item_id, i.name FROM inv_move m JOIN {wo_cost.doc_union()} d "
            "ON d.workspace_id = m.workspace_id AND d.doc_kind = m.doc_kind AND d.id = m.doc_id "
            "JOIN inv_item i ON i.workspace_id = m.workspace_id AND i.id = m.item_id "
            f"WHERE m.workspace_id = :c AND d.work_order_id = :w AND m.move_kind IN ({kinds}) "
            "AND m.doc_date >= :s AND m.doc_date < :e ORDER BY m.doc_date, m.id"
        ),
        {"c": company.id, "w": wo.id, "s": start, "e": end},
    ).all()
    receipts = ctx.db.execute(
        select(FgReceiptRow)
        .where(FgReceiptRow.workspace_id == company.id, FgReceiptRow.work_order_id == wo.id)
        .where(FgReceiptRow.status == docs.POSTED)
        .where(FgReceiptRow.doc_date >= start, FgReceiptRow.doc_date < end)
        .order_by(FgReceiptRow.doc_date, FgReceiptRow.doc_no)  # type: ignore[arg-type]
    ).scalars()
    receipts = list(receipts)
    if closed:
        parts.receipts = _closed_receipt_costs(ctx, company.id, [r.id for r in receipts])
    fees = subcontract.fees_by_receipt(ctx.db, company.id, month)
    numbers = reports.doc_numbers(ctx, company.id, {(r[1], r[2]) for r in materials})
    month_start = start.isoformat()

    def own(label: str, value: int) -> dict[str, Any]:
        return {
            "doc_kind": WorkOrderRow.__tablename__,
            "doc_id": str(wo.id),
            "doc_no": wo.doc_no,
            "doc_date": month_start,
            "label": label,
            "qty": None,
            "value_minor": value,
        }

    moves: list[dict[str, Any]] = []
    if parts.open:
        moves.append(own(WO_OPEN_LABEL, parts.open))
    for move_id, kind, doc_id, day, move_kind, qty, cost_minor, _item, name in materials:
        q = Decimal(qty)
        if closed:
            cost = int(cost_minor) if cost_minor is not None else None
        else:
            cost = _move_cost(q, parts.avgs.get(_item, Decimal(0))) + parts.residuals.get(
                move_id, 0
            )
        moves.append(
            {
                "doc_kind": kind,
                "doc_id": str(doc_id),
                "doc_no": numbers.get((kind, doc_id)),
                "doc_date": day.isoformat(),
                "label": f"{WO_LABELS[move_kind]} {name}",
                "qty": format_qty(abs(q)),
                # 領料（數量為負）使在製品增加，退料使在製品減少
                "value_minor": (-cost if q > 0 else cost) if cost is not None else None,
            }
        )
    for key, value in (("labor", parts.labor), ("overhead", parts.overhead)):
        if value:
            moves.append(own(WO_LABELS[key], value))
    for r in receipts:
        ref = {
            "doc_kind": FgReceiptRow.__tablename__,
            "doc_id": str(r.id),
            "doc_no": r.doc_no,
            "doc_date": r.doc_date.isoformat(),
        }
        if fees.get(r.id):
            moves.append(
                {**ref, "label": WO_LABELS["subcontract"], "qty": None, "value_minor": fees[r.id]}
            )
        cost_value = parts.receipts.get(r.id)
        moves.append(
            {
                **ref,
                "label": WO_LABELS["out"],
                "qty": format_qty(Decimal(r.qty)),
                "value_minor": -cost_value if cost_value is not None else None,
            }
        )
    if parts.loss:
        moves.append(own(WO_LABELS["loss"], -parts.loss))
    return {"moves": moves}


def _closed_receipt_costs(
    ctx: CommandContext, company_id: uuid.UUID, ids: list[uuid.UUID]
) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = ctx.db.execute(
        text(
            "SELECT doc_id, cost_minor FROM inv_move WHERE workspace_id = :c "
            "AND move_kind = :k AND doc_id = ANY(:ids) AND reverses_move_id IS NULL"
        ),
        {"c": company_id, "k": compute.FG_RECEIPT, "ids": ids},
    ).all()
    return {r[0]: int(r[1]) for r in rows if r[1] is not None}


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


def _date(value: str | None) -> date | None:
    if value is None or value == "":
        return None
    return routes.parse_date(value, "query_invalid", "查詢條件不正確")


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
    kind = reports.report_format(format)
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
        return reports.download(content, "inventory-ledger.xlsx", "存貨明細帳.xlsx")
    return data


@reports_router.get("/stock-status", dependencies=[Gate], response_model=None)
def read_stock_status(
    ctx: CommandContext = StockRead, format: str | None = None
) -> dict[str, Any] | Response:
    master.require_module(ctx, MODULE)
    kind = reports.report_format(format)
    data = reports.stock_status(ctx)
    if kind == "xlsx":
        content = reports.stock_status_xlsx(data, with_cost=can_see_cost(ctx))
        return reports.download(content, "stock-status.xlsx", "庫存現況.xlsx")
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
