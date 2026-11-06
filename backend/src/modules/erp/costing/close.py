"""成本結算與重新開啟（子專案 2 §5.6），命令屬於模組 `inventory`，權限 `cost:close`。

- `cost.close {acknowledge_drafts}`（月份在網址）：月份依序結算（上個月份已結算，第一個月份是
  開帳日所在月份），不能晚於今天所在月份（台北時間）。月份狀態、前置條件或未勾選的草稿不通過時
  409 `period_not_ready`，`detail.reasons` 列出全部原因。通過時在同一個交易
  `SET LOCAL erp.cost_writer = 'on'` 寫入 `inv_move.cost_minor`、`cst_item_cost`、
  `cst_period.status = closed`，寫事件 `cost.period_closed`（`occurred_on` 為月底），稽核紀錄是命令
  本身的「成本結算」，以 `audit.note` 記下月份。
- `cost.reopen {}`：只能重新開啟最近一個已結算的月份（否則 409 `period_not_ready`）；總帳已鎖定
  （`hooks.period_locked`）時 409 `period_locked`；清除該月 `cost_minor` 與成本表，寫
  `cost.period_reopened {schema, yyyymm, reverses_event_id}`。
- 單據日期檢查 `period_closed`：單據日期所在月份已結算時 409 `period_closed`。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import insert, text
from sqlmodel import Session

from src.core.problem import Problem, ensure
from src.modules.erp import date_guard
from src.modules.erp.common import docs
from src.modules.erp.costing import api, compute, hooks
from src.modules.erp.costing.entity import CostPeriodRow, ItemCostRow
from src.modules.erp.inventory import doc_lines as dl
from src.platform import audit, events
from src.platform.context import CommandContext

CLOSED_EVENT = "cost.period_closed"
REOPENED_EVENT = "cost.period_reopened"
REOPEN_LATEST_ONLY = "只能重新開啟最近一個已結算的月份"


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


def checks(db: Session, company_id: uuid.UUID, yyyymm: str, today: date) -> dict[str, Any]:
    """結算第 1 步「檢查」：草稿、負庫存與其他前置條件（負庫存只列在 `negative`）。"""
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
    return {
        "drafts": draft_rows(db, company_id, yyyymm),
        "negative": api.negative_stock(db, company_id, yyyymm),
        "preconditions": preconditions,
    }


def _cost_writer(ctx: CommandContext, on: bool) -> None:
    ctx.db.execute(
        text("SELECT set_config('erp.cost_writer', :v, true)"), {"v": "on" if on else "off"}
    )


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


def _account_id(ctx: CommandContext) -> uuid.UUID | None:
    if ctx.account is not None:
        return ctx.account.id
    return ctx.on_behalf_of_account_id


def close(ctx: CommandContext, body: dict[str, Any], yyyymm: str) -> str:
    company = ctx.require_workspace()
    month = compute.parse_month(yyyymm)
    dl.only_keys(body, {"acknowledge_drafts"})
    ack = body.get("acknowledge_drafts", False)
    ensure(isinstance(ack, bool), 422, "payload_invalid", "acknowledge_drafts 必須是 true 或 false")
    reasons = status_reasons(ctx.db, company.id, month, dl.today(ctx))
    if not reasons:
        reasons = [
            message for _code, message in api.close_preconditions.run(ctx.db, company.id, month)
        ]
        drafts = draft_rows(ctx.db, company.id, month)
        if drafts and not ack:
            reasons.append(_draft_reason(drafts))
    if reasons:
        raise not_ready(reasons)
    result = compute.compute(ctx.db, company.id, month)
    period = _period(ctx, company.id, month)
    period.status = api.CLOSED
    period.closed_at = ctx.now
    period.closed_by = _account_id(ctx)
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
        raise Problem(
            409,
            "period_locked",
            f"{m} 月的帳已經結帳鎖定，不能重新開啟 {m} 月成本。"
            f"要重新開啟，請先請會計解除 {m} 月的結帳",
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
    ctx.db.execute(
        text("DELETE FROM cst_item_cost WHERE workspace_id = :c AND yyyymm = :m"),
        {"c": company.id, "m": month},
    )
    closed_event = period.close_event_id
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
