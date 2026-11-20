"""成本結算與重新開啟（子專案 2 §5.6），命令屬於模組 `inventory`，權限 `cost:close`。

- `cost.close {acknowledge_drafts, labor_minor?, overhead_minor?}`（月份在網址）：月份依序結算
  （上個月份已結算，第一個月份是開帳日所在月份），不能晚於今天所在月份（台北時間）。月份狀態、
  前置條件或未勾選的草稿不通過時 409 `period_not_ready`，`detail.reasons` 列出全部原因。
  通過時在同一個交易 `SET LOCAL erp.cost_writer = 'on'` 寫入 `inv_move.cost_minor`、
  `cst_item_cost`、`cst_period.status = closed`，寫事件 `cost.period_closed`（`occurred_on`
  為月底），稽核紀錄是命令本身的「成本結算」，以 `audit.note` 記下月份。
  公司啟用 `manufacturing` 時 `labor_minor`、`overhead_minor`（本月直接人工與製造費用，分）必填
  且為 0 以上的整數，否則 422 `conversion_costs_required`；未啟用時必須省略或為 0（否則 422
  `payload_invalid`）。工費分攤不到任何工單時 409 `period_not_ready`。同一個交易另寫完工入庫異動的
  `cost_minor`、`cst_wo_cost` 與 `cst_period.labor_minor/overhead_minor/allocation_basis`。
- `cost.reopen {}`：只能重新開啟最近一個已結算的月份（否則 409 `period_not_ready`）；總帳已鎖定
  （`hooks.period_locked`）時 409 `period_locked`；清除該月 `cost_minor` 與成本表（含
  `cst_wo_cost` 與月份的工費三欄），寫
  `cost.period_reopened {schema, yyyymm, reverses_event_id}`。
- 單據日期檢查 `period_closed`：單據日期所在月份已結算時 409 `period_closed`。
- 結算前置條件（製造）：`subcontract_fee_filled`（本月委外完工入庫都已填加工費）、
  `wo_graph_acyclic`（本月工單用料與使用中 BOM 合併後沒有循環）。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import insert, text
from sqlmodel import Session

from src.core.problem import Problem, ensure
from src.modules.erp import date_guard
from src.modules.erp.common import docs
from src.modules.erp.costing import api, compute, hooks, wo_cost
from src.modules.erp.costing.entity import CostPeriodRow, ItemCostRow, WoCostRow
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.manufacturing import subcontract
from src.platform import audit, events
from src.platform.context import CommandContext

CLOSED_EVENT = "cost.period_closed"
REOPENED_EVENT = "cost.period_reopened"
REOPEN_LATEST_ONLY = "只能重新開啟最近一個已結算的月份"
MANUFACTURING = "manufacturing"
CONVERSION_KEYS = ("labor_minor", "overhead_minor")
# 工費上限（分）：BIGINT 以內、遠大於任何實際金額
CONVERSION_MAX = 10**15
SUBCONTRACT_FEE_FILLED = "subcontract_fee_filled"
WO_GRAPH_ACYCLIC = "wo_graph_acyclic"


def not_ready(reasons: list[str]) -> Problem:
    return Problem(409, "period_not_ready", "；".join(reasons), detail={"reasons": reasons})


def status_reasons(db: Session, company_id: uuid.UUID, yyyymm: str, today: date) -> list[str]:
    """月份本身不能結算的原因（開帳前、已結算、還沒到）。"""
    m = compute.month_number(yyyymm)
    status = api.period_status(db, company_id, yyyymm)
    if status == api.NOT_APPLICABLE:
        return [f"{m} 月在開帳日之前，不需要結算成本"]
    if status == api.CLOSED:
        return [f"{m} 月的成本已經結算過了"]
    if yyyymm > compute.month_of(today):
        return [f"{m} 月還沒到，不能結算成本"]
    return []


def draft_rows(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[dict[str, Any]]:
    """這個月份的草稿張數，名稱來自單據登記。"""
    return [
        {"doc_kind": kind, "label": docs.doc_table(kind).label, "count": n}
        for kind, n in docs.draft_counts(db, company_id, yyyymm).items()
    ]


def _draft_reason(drafts: list[dict[str, Any]]) -> str:
    total = sum(d["count"] for d in drafts)
    parts = "、".join(f"{d['label']} {d['count']} 張" for d in drafts)
    return (
        f"這個月還有 {total} 張草稿（{parts}）。請先過帳或作廢，"
        "或勾選「這些草稿日後再處理」（草稿不會算進這個月的成本）"
    )


# --- 工費（製造） -------------------------------------------------------------------------


def _conversion_required() -> Problem:
    return Problem(
        422,
        "conversion_costs_required",
        "請輸入本月的直接人工與製造費用（0 以上的金額，單位分）；沒有就填 0",
    )


def _conversion_value(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= CONVERSION_MAX else None


def conversion(manufacturing: bool, values: dict[str, object]) -> tuple[int, int]:
    """`(labor_minor, overhead_minor)`：製造公司兩者必填（0 以上的整數），否則 422
    `conversion_costs_required`；沒有製造模組時只能省略或為 0（否則 422 `payload_invalid`）。
    錯誤訊息不帶輸入值。"""
    if not manufacturing:
        if any(values.get(k) not in (None, 0) for k in CONVERSION_KEYS):
            raise Problem(422, "payload_invalid", "沒有啟用製造模組，不需要輸入直接人工與製造費用")
        return 0, 0
    got = [_conversion_value(values.get(k)) for k in CONVERSION_KEYS]
    if got[0] is None or got[1] is None:
        raise _conversion_required()
    return got[0], got[1]


def _manufacturing_checks(db: Session, company_id: uuid.UUID, yyyymm: str) -> dict[str, Any]:
    return {
        "enabled": True,
        "conversion_defaults": hooks.conversion_costs(db, company_id, yyyymm),
        "wip_open": wo_cost.wip_open(db, company_id, yyyymm),
        "subcontract_fee_missing": subcontract.missing_fees(db, company_id, yyyymm),
    }


def checks(
    db: Session, company_id: uuid.UUID, yyyymm: str, today: date, *, manufacturing: bool = False
) -> dict[str, Any]:
    """結算第 1 步「檢查」：草稿、負庫存與其他前置條件（負庫存只列在 `negative`）。
    啟用製造時另有 `manufacturing: {enabled, conversion_defaults, wip_open,
    subcontract_fee_missing}`。"""
    preconditions = [
        {"code": "period_status", "message": reason}
        for reason in status_reasons(db, company_id, yyyymm, today)
    ]
    preconditions += [
        {"code": code, "message": message}
        for code, message in api.close_preconditions.run(
            db, company_id, yyyymm, skip=frozenset({api.NO_NEGATIVE_STOCK})
        )
    ]
    out: dict[str, Any] = {
        "drafts": draft_rows(db, company_id, yyyymm),
        "negative": api.negative_stock(db, company_id, yyyymm),
        "preconditions": preconditions,
    }
    if manufacturing:
        out["manufacturing"] = _manufacturing_checks(db, company_id, yyyymm)
    return out


def _cost_writer(ctx: CommandContext, on: bool) -> None:
    ctx.db.execute(
        text("SELECT set_config('erp.cost_writer', :v, true)"), {"v": "on" if on else "off"}
    )


def _write_receipts(ctx: CommandContext, company_id: uuid.UUID, month: compute.MonthCost) -> None:
    """完工入庫異動的 `cost_minor`：已過帳的入庫單是入庫成本，作廢的原異動與反向異動都是 0。"""
    start, end = docs.month_range(month.yyyymm)
    params: dict[str, Any] = {"c": company_id, "s": start, "e": end, "k": compute.FG_RECEIPT}
    month_moves = (
        "m.workspace_id = :c AND m.doc_date >= :s AND m.doc_date < :e AND m.move_kind = :k"
    )
    ctx.db.execute(text(f"UPDATE inv_move m SET cost_minor = 0 WHERE {month_moves}"), params)
    costs = month.production.receipt_costs()
    if not costs:
        return
    ids = list(costs)
    ctx.db.execute(
        text(
            "UPDATE inv_move m SET cost_minor = v.cost "
            "FROM unnest(CAST(:ids AS uuid[]), CAST(:costs AS bigint[])) AS v(doc_id, cost) "
            f"WHERE {month_moves} AND m.doc_id = v.doc_id AND m.reverses_move_id IS NULL"
        ),
        {**params, "ids": ids, "costs": [costs[i] for i in ids]},
    )


def _wo_rows(company_id: uuid.UUID, month: compute.MonthCost) -> list[dict[str, Any]]:
    rows = []
    for order in month.production.orders:
        row: dict[str, Any] = {
            "workspace_id": company_id,
            "yyyymm": month.yyyymm,
            "work_order_id": order.input.id,
            "loss_minor": order.loss,
            "fg_qty": order.input.fg_qty,
            "hours": order.input.hours,
        }
        for prefix, cols in (
            ("open", order.input.open),
            ("in", order.in_),
            ("out", order.out),
            ("end", order.end),
        ):
            row.update({f"{prefix}_{p}": cols[p] for p in wo_cost.PARTS})
        rows.append(row)
    return rows


def _write(ctx: CommandContext, company_id: uuid.UUID, month: compute.MonthCost) -> None:
    start, end = docs.month_range(month.yyyymm)
    avgs = {
        i: c.avg for i, c in month.items.items() if c.qty_by_kind.keys() & set(compute.AVG_COSTED)
    }
    _cost_writer(ctx, True)
    if avgs:
        ctx.db.execute(
            text(
                f"UPDATE inv_move m SET cost_minor = {compute.COST_EXPR} "
                f"FROM {compute.AVG_TABLE} "
                "WHERE m.workspace_id = :c AND m.item_id = a.item_id "
                "AND m.doc_date >= :s AND m.doc_date < :e AND m.move_kind = ANY(:kinds)"
            ),
            {
                "c": company_id,
                "s": start,
                "e": end,
                "kinds": list(compute.AVG_COSTED),
                **compute.avg_params(avgs),
            },
        )
    _write_receipts(ctx, company_id, month)
    residuals = [c.residual for c in month.items.values() if c.residual is not None]
    for move_id, delta in residuals:
        ctx.db.execute(
            text("UPDATE inv_move SET cost_minor = cost_minor + :d WHERE id = :i"),
            {"d": delta, "i": move_id},
        )
    _cost_writer(ctx, False)
    rows = [
        {
            "workspace_id": company_id,
            "yyyymm": month.yyyymm,
            "item_id": c.item_id,
            "open_qty": c.open_qty,
            "open_value": c.open_value,
            "in_valued_qty": c.in_valued_qty,
            "in_valued_value": c.in_valued_value,
            "in_avg_qty": c.in_avg_qty,
            "in_avg_value": c.in_avg_value,
            "sources": c.sources(),
            "avg_unit_cost": c.avg,
            "out_qty": c.out_qty,
            "out_value": c.out_value,
            "end_qty": c.end_qty,
            "end_value": c.end_value,
        }
        for c in month.items.values()
    ]
    if rows:
        ctx.db.execute(insert(ItemCostRow.__table__), rows)  # type: ignore[attr-defined]
    wo_rows = _wo_rows(company_id, month)
    if wo_rows:
        ctx.db.execute(insert(WoCostRow.__table__), wo_rows)  # type: ignore[attr-defined]


def _period(ctx: CommandContext, company_id: uuid.UUID, yyyymm: str) -> CostPeriodRow:
    row = ctx.db.get(
        CostPeriodRow,
        {"workspace_id": company_id, "yyyymm": yyyymm},
        with_for_update=True,
        populate_existing=True,
    )
    if row is None:
        row = CostPeriodRow(
            workspace_id=company_id, yyyymm=yyyymm, status=api.OPEN, updated_at=ctx.now
        )
        ctx.db.add(row)
    return row


def close(ctx: CommandContext, body: dict[str, Any], yyyymm: str) -> str:
    company = ctx.require_workspace()
    month = compute.parse_month(yyyymm)
    dl.only_keys(body, {"acknowledge_drafts", *CONVERSION_KEYS})
    ack = body.get("acknowledge_drafts", False)
    ensure(isinstance(ack, bool), 422, "payload_invalid", "acknowledge_drafts 必須是 true 或 false")
    manufacturing = MANUFACTURING in company.modules
    labor, overhead = conversion(manufacturing, body)
    reasons = status_reasons(ctx.db, company.id, month, dl.today(ctx))
    if not reasons:
        ctx.db.info[api.CLOSE_COMMAND_KEY] = True
        try:
            reasons = [
                message for _code, message in api.close_preconditions.run(ctx.db, company.id, month)
            ]
        finally:
            ctx.db.info.pop(api.CLOSE_COMMAND_KEY, None)
        drafts = draft_rows(ctx.db, company.id, month)
        if drafts and not ack:
            reasons.append(_draft_reason(drafts))
    if reasons:
        raise not_ready(reasons)
    result = compute.compute(ctx.db, company.id, month, labor_minor=labor, overhead_minor=overhead)
    allocation = result.production.allocation
    if allocation.blocked:
        raise not_ready([allocation.notice or wo_cost.NO_TARGET])
    period = _period(ctx, company.id, month)
    period.status = api.CLOSED
    period.labor_minor = labor if manufacturing else None
    period.overhead_minor = overhead if manufacturing else None
    period.allocation_basis = allocation.basis
    period.closed_at = ctx.now
    period.closed_by = docs.account_id(ctx)
    period.row_version += 1
    period.updated_at = ctx.now
    ctx.db.flush()
    _write(ctx, company.id, result)
    period.close_event_id = events.emit(
        ctx, CLOSED_EVENT, None, compute.event_payload(result), occurred_on=compute.last_day(month)
    )
    ctx.db.add(period)
    audit.note(
        ctx,
        target_kind="cost",
        target_id=None,
        changes={"yyyymm": {"from": None, "to": month}, "status": {"from": "open", "to": "closed"}},
    )
    return month


def reopen(ctx: CommandContext, body: dict[str, Any], yyyymm: str) -> str:
    company = ctx.require_workspace()
    month = compute.parse_month(yyyymm)
    dl.only_keys(body, set())
    if api.last_closed(ctx.db, company.id) != month:
        raise not_ready([REOPEN_LATEST_ONLY])
    if hooks.period_locked(ctx.db, company.id, month):
        m = compute.month_number(month)
        contact = hooks.locked_contact(ctx.db, company.id, month) or "記帳士或老闆"
        raise Problem(
            409,
            "period_locked",
            f"{m} 月的帳已經結帳鎖定，不能重新開啟 {m} 月成本。"
            f"要重新開啟，請先請{contact}重新開啟 {m} 月的帳",
            detail={"yyyymm": month},
        )
    period = _period(ctx, company.id, month)
    start, end = docs.month_range(month)
    _cost_writer(ctx, True)
    ctx.db.execute(
        text(
            "UPDATE inv_move SET cost_minor = NULL WHERE workspace_id = :c "
            "AND doc_date >= :s AND doc_date < :e AND cost_minor IS NOT NULL"
        ),
        {"c": company.id, "s": start, "e": end},
    )
    _cost_writer(ctx, False)
    for table in (ItemCostRow.__tablename__, WoCostRow.__tablename__):
        ctx.db.execute(
            text(f"DELETE FROM {table} WHERE workspace_id = :c AND yyyymm = :m"),
            {"c": company.id, "m": month},
        )
    closed_event = period.close_event_id
    period.labor_minor = None
    period.overhead_minor = None
    period.allocation_basis = None
    period.status = api.OPEN
    period.closed_at = None
    period.closed_by = None
    period.close_event_id = None
    period.row_version += 1
    period.updated_at = ctx.now
    ctx.db.add(period)
    events.emit(
        ctx,
        REOPENED_EVENT,
        None,
        {"schema": 1, "yyyymm": month, "reverses_event_id": closed_event},
        reverses_event_id=closed_event,
        occurred_on=compute.last_day(month),
    )
    audit.note(
        ctx,
        target_kind="cost",
        target_id=None,
        changes={"yyyymm": {"from": None, "to": month}, "status": {"from": "closed", "to": "open"}},
    )
    return month


# --- 單據日期檢查 -------------------------------------------------------------------------


def _period_closed(ctx: CommandContext, doc_date: date, _doc_kind: str) -> Problem | None:
    month = compute.month_of(doc_date)
    if not api.is_closed(ctx.db, ctx.require_workspace().id, month):
        return None
    m = doc_date.month
    return Problem(
        409,
        "period_closed",
        f"{m} 月的成本已經結算。要補 {m} 月的單據，請先請會計重新開啟 {m} 月成本",
        detail={"yyyymm": month},
    )


date_guard.register(date_guard.PERIOD_CLOSED, _period_closed)


# --- 結算前置條件（製造） ---------------------------------------------------------------


def _subcontract_fee_filled(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[str]:
    return [
        f"委外工單 {r['work_order_no']} 的完工入庫 {r['doc_no']} 還沒填加工費"
        for r in subcontract.missing_fees(db, company_id, yyyymm)
    ]


def _wo_graph_acyclic(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[str]:
    inputs = wo_cost.load(db, company_id, yyyymm)
    if not inputs.orders:
        return []
    reason = wo_cost.cycle_reason(db, company_id, inputs)
    return [reason] if reason is not None else []


api.close_preconditions.register(SUBCONTRACT_FEE_FILLED, _subcontract_fee_filled)
api.close_preconditions.register(WO_GRAPH_ACYCLIC, _wo_graph_acyclic)
