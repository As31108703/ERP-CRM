"""營業稅期（`acc_vat_period`，細部設計 §5.13）：清單、一期的七個步驟、準備完成、月份重開的確認。

**清單**（`list_out`）：公司的第一個營業稅期（開帳日所屬）到今天所屬的期別（加上之後已有資料列的），
新的在前；每列 `{period, period_label, status, status_label, due_date, days_left}`。沒有資料列的
期別是 `open`（尚未準備）。

**一期**（`detail_out`）：`steps`（WorkflowStep，key 依序 `months`、`output`、`input`、
`differences`、`compute`、`files`、`filing`）、`notices`（`VatResult.notices` 依步驟）、
`tables`（`output`、`input`、`compute` 三步的數字表）、`differences`、`files`（準備完成後的
四個下載檔，`vat.files`）、`needs_carry_forward_in`（只有第一期）、`actions`（依狀態與權限）、
`result: {source_registered, mixed_exempt}`。
`open` 的期別即時試算；`prepared`／`filed` 顯示準備當時的結果快照。

**準備完成**（`prepare`，`vat_period.prepare {carry_forward_in?}`，`vat:prepare`）：
- 已申報的期別 409 `vat_period_filed`（要先重新開啟）；下一期已申報時也 409 `vat_period_filed`
  （重新準備會改變下一期的上期留抵）；
- 期別內（開帳月以後）的月份都要已結帳，上一期（第一期除外）要已準備完成，否則 409 `vat_not_ready`；
- 第一期 `carry_forward_in` 必填（0 以上整數元），之後的期別不能給（取上一期的 115）；
- 寫 `result_json`（`VatResult` 加上各月份當時的重開次數）、`status = prepared`。
`prepared` 的期別可以再準備一次（重算）。準備之後月份又重開過，或上一期重新準備後留抵變了，第 5 步
提醒「請再按一次準備完成」（`stale_reasons`，Task 19 標記已申報前也看這份）。

**月份重開**（`closing.month.register_reopen_check`）：月份所屬的營業稅期已申報時，重開要勾選
「這個月份的 401 已經申報，重開後的變動可能需要更正申報」。
"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, Column, Date, LargeBinary, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel

from src.core import clock
from src.core.problem import Problem
from src.modules.erp.accounting.closing import month as closing_month
from src.modules.erp.accounting.vat import compute as vat_compute
from src.modules.erp.accounting.vat import differences as vat_differences
from src.modules.erp.accounting.vat import files as vat_files
from src.modules.erp.accounting.vat import input_docs, input_import, periods
from src.modules.erp.accounting.vat.compute import VatResult
from src.modules.erp.accounting.voucher import periods as gl_periods
from src.modules.erp.accounting.voucher.entity import AccPeriodRow
from src.modules.erp.accounting.voucher.messages import yuan
from src.modules.erp.common import master, routes
from src.modules.erp.common.settings import opening_date
from src.platform import audit
from src.platform.context import CommandContext

TABLE = "acc_vat_period"
TARGET = "vat_period"
OPEN = "open"
PREPARED = "prepared"
FILED = "filed"
STATUS_LABELS: dict[str, str] = {OPEN: "尚未準備", PREPARED: "準備完成", FILED: "已申報"}
PREPARE = "vat_period.prepare"
MARK_FILED = "vat_period.mark_filed"
REOPEN = "vat_period.reopen"
STEP_STATUS_LABELS: dict[str, str] = {
    "done": "已完成",
    "todo": "還沒完成",
    "blocked": "要先處理",
    "warn": "有提醒",
}
REOPEN_PROMPT = "這個月份的 401 已經申報，重開後的變動可能需要更正申報"
STALE_MONTH = "月份重新開啟過，請再按一次準備完成"
STALE_CARRY = "上一期重新準備過，上期累積留抵稅額變了，請再按一次準備完成"
STALE_INPUT = "進項憑證在準備後有變動，請重新準備"
STALE_OUTPUT = "銷項發票在準備後有變動，請重新準備"
MIXED_EXEMPT_HINT = "不會產生結轉傳票，請以手動傳票記錄"
REOPEN_COUNTS = "month_reopen_counts"


class VatPeriodRow(SQLModel, table=True):
    __tablename__ = TABLE

    company_id: uuid.UUID = Field(primary_key=True)
    period: str = Field(primary_key=True)
    cycle: str
    status: str = OPEN
    carry_forward_in: int | None = Field(default=None, sa_column=Column(BigInteger))
    result_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB))
    prepared_at: datetime | None = master.tz(nullable=True)  # type: ignore[assignment]
    prepared_by: uuid.UUID | None = None
    filed_on: date | None = Field(default=None, sa_column=Column(Date))
    filed_at: datetime | None = master.tz(nullable=True)  # type: ignore[assignment]
    filed_by: uuid.UUID | None = None
    filing_ref: str | None = None
    settlement_voucher_id: uuid.UUID | None = None
    # 標記已申報時的進銷項媒體檔（Task 19 m2）
    media_snapshot: bytes | None = Field(default=None, sa_column=Column(LargeBinary))
    row_version: int = 1
    created_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]
    updated_at: datetime = master.tz(nullable=False)  # type: ignore[assignment]


audit.register_target(TARGET, "營業稅期")
audit.register_table(TABLE, ("status", "carry_forward_in", "filed_on", "filing_ref"))


# --- 共用 -------------------------------------------------------------------------------------


def _missing() -> Problem:
    return Problem(404, "record_missing", "找不到這一期的營業稅")


def cycle_of(db: Session, company_id: uuid.UUID) -> str:
    return input_docs.cycle_of(db, company_id)


def resolve(db: Session, company_id: uuid.UUID, value: object) -> str:
    """路徑上的期別：格式正確（雙月期是雙數月），而且不早於公司的第一期；否則 404。"""
    cycle = cycle_of(db, company_id)
    period = periods.parse(value, cycle)
    if period is None or period < periods.first_period(db, company_id, cycle):
        raise _missing()
    return period


def row_of(
    db: Session,
    company_id: uuid.UUID,
    period: str,
    *,
    lock: bool = False,
    share: bool = False,
) -> VatPeriodRow | None:
    """`lock`：FOR UPDATE；`share`：FOR SHARE（只要它在這個交易期間不被改）。"""
    stmt = select(VatPeriodRow).where(
        VatPeriodRow.company_id == company_id, VatPeriodRow.period == period
    )
    if lock:
        stmt = stmt.with_for_update()
    elif share:
        stmt = stmt.with_for_update(read=True)
    return db.execute(stmt.execution_options(populate_existing=True)).scalars().first()


def status_of(row: VatPeriodRow | None) -> str:
    return row.status if row is not None else OPEN


def _today(ctx: CommandContext) -> date:
    return ctx.now.astimezone(clock.TAIPEI).date()


def head(
    db: Session,
    company_id: uuid.UUID,
    period: str,
    today: date,
    *,
    cycle: str | None = None,
    row: VatPeriodRow | None | bool = False,
) -> dict[str, Any]:
    """清單的一列；`cycle`、`row`（False 表示還沒讀）由呼叫端先讀好時不再查。"""
    cycle = cycle or cycle_of(db, company_id)
    if row is False:
        row = row_of(db, company_id, period)
    status = status_of(row if isinstance(row, VatPeriodRow) else None)
    due = periods.due_date(period, cycle)
    return {
        "period": period,
        "period_label": periods.label(period, cycle),
        "status": status,
        "status_label": STATUS_LABELS[status],
        "due_date": due.isoformat(),
        "days_left": (due - today).days,
    }


def list_out(ctx: CommandContext) -> list[dict[str, Any]]:
    company_id = ctx.require_workspace().id
    cycle = cycle_of(ctx.db, company_id)
    today = _today(ctx)
    first = periods.first_period(ctx.db, company_id, cycle)
    stored = {
        r.period: r
        for r in ctx.db.execute(
            select(VatPeriodRow).where(VatPeriodRow.company_id == company_id)
        ).scalars()
        if periods.parse(r.period, cycle) is not None
    }
    last = max([periods.period_of(today, cycle), *stored])
    out: list[str] = []
    current = first
    while current <= last:
        out.append(current)
        current = periods.next_period(current, cycle)
    return [
        head(ctx.db, company_id, p, today, cycle=cycle, row=stored.get(p)) for p in reversed(out)
    ]


def months_needed(db: Session, company_id: uuid.UUID, period: str) -> list[str]:
    """期別內要結帳的月份（開帳月以後）。"""
    first_month = gl_periods.period_of(opening_date(db, company_id))
    return [m for m in periods.months_of(period, cycle_of(db, company_id)) if m >= first_month]


def _month_short(yyyymm: str) -> str:
    return f"{int(yyyymm[4:])} 月"


def _reopen_counts(db: Session, company_id: uuid.UUID, months: list[str]) -> dict[str, int]:
    rows = db.execute(
        select(AccPeriodRow).where(
            AccPeriodRow.company_id == company_id,
            AccPeriodRow.period.in_(months),  # type: ignore[attr-defined]
        )
    ).scalars()
    found = {r.period: r.reopen_count for r in rows}
    return {m: found.get(m, 0) for m in months}


def stale_reasons(db: Session, company_id: uuid.UUID, period: str) -> list[str]:
    """準備完成之後才變動、需要再準備一次的原因（只看 `prepared` 的期別）。"""
    row = row_of(db, company_id, period)
    if row is None or row.status != PREPARED or not row.result_json:
        return []
    out: list[str] = []
    months = months_needed(db, company_id, period)
    then = row.result_json.get(REOPEN_COUNTS) or {}
    now = _reopen_counts(db, company_id, months)
    if any(now[m] != int(then.get(m, 0)) for m in months):
        out.append(STALE_MONTH)
    cycle = cycle_of(db, company_id)
    if period != periods.first_period(db, company_id, cycle):
        previous = vat_compute.previous_carry_forward(db, company_id, period)
        if previous is not None and previous != row.carry_forward_in:
            out.append(STALE_CARRY)
    # 準備之後才登錄或改動的憑證（例如補上供應商發票、費用的發票日期在這一期）：即時重算比對
    counted, _excluded = vat_compute.counted_input_docs(db, company_id, period)
    if vat_compute.input_totals(db, company_id, counted) != row.result_json.get("input"):
        out.append(STALE_INPUT)
    live_tax = vat_compute.live_output_tax(db, company_id, period)
    if live_tax is not None and live_tax != row.result_json["output"]["total_tax"]:
        out.append(STALE_OUTPUT)
    return out


def result_of(row: VatPeriodRow) -> VatResult:
    assert row.result_json is not None
    fields = set(VatResult.__dataclass_fields__)
    return vat_compute.from_json({k: v for k, v in row.result_json.items() if k in fields})


# --- 步驟 -------------------------------------------------------------------------------------


def _step(
    key: str,
    title: str,
    why: str,
    status: str,
    summary: str,
    *,
    required: bool = False,
    reasons: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "title": title,
        "why": why,
        "status": status,
        "status_label": STEP_STATUS_LABELS[status],
        "required": required,
        "summary": summary,
        "reasons": reasons or [],
        "fix": None,
        "ack": None,
    }


def _input_docs_link(period: str) -> str:
    return f"/erp/accounting/input-docs?vat_period={period}"


def _months_step(db: Session, company_id: uuid.UUID, period: str) -> dict[str, Any]:
    reasons = [
        {
            "text": f"{_month_short(m)}還沒結帳",
            "link": f"/erp/accounting/closing/{m}",
        }
        for m in months_needed(db, company_id, period)
        if not gl_periods.is_locked(db, company_id, m)
    ]
    if reasons:
        summary = "月份都結帳後才能按「準備完成」；還沒結帳也可以先看試算"
        return _step(
            "months",
            "月份都已結帳",
            "401 的數字要以結帳後的帳為準",
            "blocked",
            summary,
            required=True,
            reasons=reasons,
        )
    return _step(
        "months",
        "月份都已結帳",
        "401 的數字要以結帳後的帳為準",
        "done",
        "這一期的月份都已結帳",
        required=True,
    )


def _output_step(result: VatResult) -> dict[str, Any]:
    why = "電子發票模組的銷項發票彙總，依 401 申報書的列分開"
    if not result.source_registered:
        return _step("output", "銷項", why, "warn", "沒有電子發票資料，銷項由記帳士在申報系統填列")
    summary = (
        f"銷項稅額 {yuan(result.output['total_tax'])} 元；使用發票 {result.invoices_used} 份、"
        f"作廢 {result.voided_count} 張"
    )
    return _step("output", "銷項", why, "done", summary)


def _input_step(
    db: Session, company_id: uuid.UUID, period: str, result: VatResult
) -> dict[str, Any]:
    why = "這一期可以扣抵的進項發票，依扣抵代號與憑證種類彙總"
    link = _input_docs_link(period)
    reasons: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for month in periods.months_of(period, cycle_of(db, company_id)):
        missing += input_docs.missing_supplier_invoices(db, company_id, month)
    if missing:
        total = sum(int(m["total"]) for m in missing)
        reasons.append(
            {
                "text": f"已過帳但沒有發票號碼的進貨單 {len(missing)} 張，金額 {yuan(total)} 元，"
                "補上後才能扣抵",
                "link": link,
            }
        )
    unmatched = input_import.open_count(db, company_id, period)
    if unmatched:
        reasons.append({"text": f"大平台進項發票有 {unmatched} 張和帳上對不上", "link": link})
    summary = f"得扣抵進項稅額 {yuan(result.input['deductible_tax'])} 元"
    return _step("input", "進項", why, "warn" if reasons else "done", summary, reasons=reasons)


def _differences_step(items: list[dict[str, Any]]) -> dict[str, Any]:
    why = "帳上的銷項、進項稅額和發票的差異，每一項都要說得出原因"
    if not items:
        return _step("differences", "帳與發票的差異", why, "done", "帳上的稅額和發票一致")
    review = sum(1 for i in items if i["needs_review"])
    summary = f"有 {len(items)} 項差異"
    if review:
        summary += f"，其中 {review} 項找不到原因要確認"
    return _step("differences", "帳與發票的差異", why, "warn" if review else "done", summary)


def _compute_step(status: str, result: VatResult, stale: list[str]) -> dict[str, Any]:
    why = "銷項稅額減掉進項稅額與上期留抵，算出這一期要繳或留抵的稅"
    if result.payable:
        summary = f"本期應繳 {yuan(result.payable)} 元"
    elif result.refund:
        summary = f"本期應退 {yuan(result.refund)} 元"
        if result.carry_forward_out:
            summary += f"，累積留抵 {yuan(result.carry_forward_out)} 元"
    elif result.refundable:
        summary = f"本期留抵 {yuan(result.refundable)} 元"
    else:
        summary = "本期不用繳稅，也沒有留抵"
    reasons = [{"text": s, "link": None} for s in stale]
    if status == OPEN:
        state = "todo"
        summary += "（試算，按「準備完成」後固定）"
    else:
        state = "warn" if reasons else "done"
    return _step("compute", "計算", why, state, summary, reasons=reasons)


def _files_step(status: str) -> dict[str, Any]:
    why = "401 申報書檔與進銷項媒體檔，拿到財政部的申報系統上傳"
    if status == OPEN:
        return _step("files", "下載申報檔", why, "todo", "準備完成後可以下載申報檔")
    return _step("files", "下載申報檔", why, "done", "下載後到財政部的申報系統申報")


def _filing_step(row: VatPeriodRow | None) -> dict[str, Any]:
    why = "在財政部的申報系統申報後，回來標記已申報，系統會做營業稅結轉傳票"
    if row is not None and row.status == FILED:
        when = row.filed_on.isoformat() if row.filed_on else ""
        summary = f"已於 {when} 申報" if when else "已申報"
        if row.filing_ref:
            summary += f"，收執編號 {row.filing_ref}"
        return _step("filing", "標記已申報", why, "done", summary)
    return _step("filing", "標記已申報", why, "todo", "申報後回來按「標記已申報」")


# --- 表格 -------------------------------------------------------------------------------------


def _col(key: str, label: str, numeric: bool) -> dict[str, Any]:
    return {"key": key, "label": label, "numeric": numeric}


def _tables(result: VatResult) -> dict[str, Any]:
    output = {
        "columns": [
            _col("label", "項目", False),
            _col("net", "銷售額", True),
            _col("tax", "稅額", True),
        ],
        "rows": [
            {"key": r["key"], "cells": {"label": r["label"], "net": r["net"], "tax": r["tax"]}}
            for r in result.output["rows"]
        ],
    }
    p, f = vat_compute.PURCHASES, vat_compute.FIXED_ASSETS
    input_rows = []
    for key, label in vat_compute.INPUT_CATEGORY_LABELS.items():
        cell = result.input["by_category"][key]
        input_rows.append(
            {
                "key": key,
                "cells": {
                    "label": label,
                    "purchases_net": cell[p]["net"],
                    "purchases_tax": cell[p]["tax"],
                    "fixed_net": cell[f]["net"],
                    "fixed_tax": cell[f]["tax"],
                },
            }
        )
    nd = result.input["non_deductible"]
    input_rows.append(
        {
            "key": "non_deductible",
            "cells": {
                "label": "不得扣抵（不計入扣抵）",
                "purchases_net": nd["net"],
                "purchases_tax": nd["tax"],
                "fixed_net": None,
                "fixed_tax": None,
            },
        }
    )
    inputs = {
        "columns": [
            _col("label", "憑證種類", False),
            _col("purchases_net", "進貨及費用金額", True),
            _col("purchases_tax", "進貨及費用稅額", True),
            _col("fixed_net", "固定資產金額", True),
            _col("fixed_tax", "固定資產稅額", True),
        ],
        "rows": input_rows,
    }
    lines = [
        ("101", "本期銷項稅額合計", result.output["total_tax"]),
        ("107", "得扣抵進項稅額合計", result.input["deductible_tax"]),
        ("108", "上期累積留抵稅額", result.carry_forward_in),
        ("111", "本期應實繳稅額", result.payable),
        ("112", "本期申報留抵稅額", result.refundable),
        ("113", "得退稅限額合計", result.refund_limit),
        ("114", "本期應退稅額", result.refund),
        ("115", "本期累積留抵稅額", result.carry_forward_out),
    ]
    compute = {
        "columns": [
            _col("code", "代號", False),
            _col("label", "項目", False),
            _col("amount", "金額", True),
        ],
        "rows": [
            {"key": code, "cells": {"code": code, "label": label, "amount": amount}}
            for code, label, amount in lines
        ],
    }
    return {"output": output, "input": inputs, "compute": compute}


# --- 一期 -------------------------------------------------------------------------------------


def _actions(
    ctx: CommandContext, row: VatPeriodRow | None, result: VatResult, months_ok: bool
) -> list[dict[str, Any]]:
    status = status_of(row)
    out: list[dict[str, Any]] = []
    if status in (OPEN, PREPARED) and routes.may_run(ctx, PREPARE):
        action: dict[str, Any] = {
            "verb": "prepare",
            "label": "準備完成" if status == OPEN else "重新準備",
        }
        if not months_ok:
            action["hint"] = "這一期的月份都結帳後才能按準備完成"
        out.append(action)
    if status == PREPARED and routes.may_run(ctx, MARK_FILED):
        action = {"verb": "mark_filed", "label": "標記 401 已申報"}
        if result.mixed_exempt:
            action["hint"] = MIXED_EXEMPT_HINT
        out.append(action)
    if status == FILED and routes.may_run(ctx, REOPEN):
        out.append({"verb": "reopen", "label": "重新開啟營業稅期"})
    return out


def files_out(
    ctx: CommandContext, period: str, row: VatPeriodRow | None, result: VatResult
) -> list[dict[str, Any]]:
    """申報檔的下載（準備完成或已申報的期別才有；兼營時沒有 401 申報書檔，`vat_files.entries`）。"""
    if status_of(row) == OPEN:
        return []
    return vat_files.entries(
        ctx.require_workspace().tax_id or "", period, mixed_exempt=result.mixed_exempt
    )


def _files_notices(ctx: CommandContext, status: str, result: VatResult) -> list[dict[str, str]]:
    """第 6 步的提醒：申報人資料還沒填、兼營要用 403、申報書有負數欄位。"""
    if status == OPEN:
        return []
    out: list[dict[str, str]] = []
    company_id = ctx.require_workspace().id
    missing = vat_files.missing_filer(ctx.db, company_id)
    if missing:
        out.append({"step": "files", "text": vat_files.missing_notice(missing)})
    if result.mixed_exempt:
        out.append({"step": "files", "text": vat_files.MIXED_EXEMPT_NOTICE})
    elif vat_files.negative_codes(result):
        out.append({"step": "files", "text": vat_files.NEGATIVE_NOTICE})
    return out


def detail_out(ctx: CommandContext, period: str) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    cycle = cycle_of(ctx.db, company_id)
    data = head(ctx.db, company_id, period, _today(ctx))
    row = row_of(ctx.db, company_id, period)
    status = status_of(row)
    if status == OPEN:
        result = vat_compute.compute(ctx.db, company_id, period)
    else:
        assert row is not None
        result = result_of(row)
    stale = stale_reasons(ctx.db, company_id, period)
    items = vat_differences.differences(ctx.db, company_id, period, result)
    months = _months_step(ctx.db, company_id, period)
    steps = [
        months,
        _output_step(result),
        _input_step(ctx.db, company_id, period, result),
        _differences_step(items),
        _compute_step(status, result, stale),
        _files_step(status),
        _filing_step(row),
    ]
    data.update(
        {
            "cycle": cycle,
            "steps": steps,
            "notices": result.tagged_notices() + _files_notices(ctx, status, result),
            "tables": _tables(result),
            "differences": [
                {**i, "kind_label": vat_differences.KIND_LABELS[i["kind"]]} for i in items
            ],
            "files": files_out(ctx, period, row, result),
            "needs_carry_forward_in": period == periods.first_period(ctx.db, company_id, cycle),
            "carry_forward_in": result.carry_forward_in,
            "actions": _actions(ctx, row, result, months["status"] == "done"),
            "result": {
                "source_registered": result.source_registered,
                "mixed_exempt": result.mixed_exempt,
            },
        }
    )
    return data


# --- 準備完成 ---------------------------------------------------------------------------------


def _not_ready(message: str, **detail: Any) -> Problem:
    return Problem(409, "vat_not_ready", message, detail=detail or None)


def _carry_value(body: dict[str, Any], first: bool) -> int | None:
    if not first:
        if "carry_forward_in" in body:
            raise Problem(422, "payload_invalid", "上期累積留抵稅額由上一期的結果帶入，不用填")
        return None
    value = body.get("carry_forward_in")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise Problem(
            422,
            "payload_invalid",
            "這是第一期，請填上期累積留抵稅額（整數元，沒有就填 0）",
        )
    return value


def _ensure_row(
    ctx: CommandContext, company_id: uuid.UUID, period: str, cycle: str
) -> VatPeriodRow:
    row = row_of(ctx.db, company_id, period, lock=True)
    if row is not None:
        return row
    row = VatPeriodRow(
        company_id=company_id,
        period=period,
        cycle=cycle,
        status=OPEN,
        row_version=1,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    return row


def prepare(ctx: CommandContext, body: dict[str, Any], period_value: str) -> str:
    master.require_module(ctx, "accounting")
    if not set(body) <= {"carry_forward_in"}:
        raise Problem(422, "payload_invalid", "欄位不正確")
    company_id = ctx.require_workspace().id
    period = resolve(ctx.db, company_id, period_value)
    cycle = cycle_of(ctx.db, company_id)
    first = period == periods.first_period(ctx.db, company_id, cycle)
    carry = _carry_value(body, first)
    # 依期別順序加鎖：這一期，再下一期
    row = _ensure_row(ctx, company_id, period, cycle)
    following = periods.next_period(period, cycle)
    nxt = row_of(ctx.db, company_id, following, lock=True)
    label = periods.label(period, cycle)
    if row.status == FILED:
        raise Problem(
            409,
            "vat_period_filed",
            f"{label}的營業稅已經申報，要重新準備請先重新開啟這一期",
        )
    if nxt is not None and nxt.status == FILED:
        raise Problem(
            409,
            "vat_period_filed",
            f"下一期（{periods.label(following, cycle)}）已經申報，重新準備這一期會改變它的上期"
            "累積留抵；請先重新開啟下一期",
        )
    open_months = [
        m
        for m in months_needed(ctx.db, company_id, period)
        if not gl_periods.is_locked(ctx.db, company_id, m)
    ]
    if open_months:
        names = "、".join(_month_short(m) for m in open_months)
        raise _not_ready(f"{label}還不能準備完成：{names}還沒結帳", months=open_months)
    if not first:
        previous = periods.previous_period(period, cycle)
        before = row_of(ctx.db, company_id, previous)
        if status_of(before) == OPEN:
            raise _not_ready(
                f"上一期（{periods.label(previous, cycle)}）還沒準備完成，請先準備上一期",
                previous=previous,
            )
        carry = vat_compute.previous_carry_forward(ctx.db, company_id, period) or 0
    assert carry is not None
    result = vat_compute.compute(ctx.db, company_id, period, carry_forward_in=carry)
    before_status = row.status
    snapshot = result.to_json()
    snapshot[REOPEN_COUNTS] = _reopen_counts(
        ctx.db, company_id, months_needed(ctx.db, company_id, period)
    )
    row.cycle = cycle
    row.status = PREPARED
    row.carry_forward_in = carry
    row.result_json = snapshot
    row.prepared_at = ctx.now
    row.prepared_by = ctx.account.id if ctx.account is not None else None
    row.row_version += 1
    row.updated_at = ctx.now
    ctx.db.add(row)
    ctx.db.flush()
    audit.note(
        ctx,
        target_kind=TARGET,
        target_id=period,
        changes={
            "status": {"from": before_status, "to": PREPARED},
            "carry_forward_in": {"from": None, "to": carry},
            "payable": {"from": None, "to": result.payable},
            "carry_forward_out": {"from": None, "to": result.carry_forward_out},
        },
    )
    return period


# --- 月份重開的確認 ---------------------------------------------------------------------------


def _reopen_check(db: Session, company_id: uuid.UUID, yyyymm: str) -> str | None:
    if len(yyyymm) != 6 or yyyymm[4:] == "13":
        return None
    day = date(int(yyyymm[:4]), int(yyyymm[4:]), 1)
    period = periods.period_of(day, cycle_of(db, company_id))
    return REOPEN_PROMPT if periods.is_filed(db, company_id, period) else None


closing_month.register_reopen_check(_reopen_check)
