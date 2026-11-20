"""訂閱費帳單（`billing_bill`，細部設計 §5.5.4；migration `20261104000505_billing_bills.sql`）。

平台層資料表，不屬於任何公司的範圍。這個檔案不 import 業務模組：在營運公司開訂單與出貨單只在
`issue.py`，平台後台（`platform_api.py`）因此可以使用這裡的函式。

- 期間：`period_start` 是台北日期，`period_end` 是下一期的開始日（不含），
  `due_date = period_start`（計畫裁定 22）。訂閱的 `current_period_*` 取帳單期間的台北午夜
  （`subscription.taipei_midnight`）。
- 金額：`quote` 依方案價格（月繳或年繳）加上加購人數 × 加購單價得到未稅金額，稅額以
  `core/tax.add_tax`（應稅 5%）計算；與營運公司出貨單的金額相同（`issue.py` 過帳後比對）。
- 已付：`pay` 改帳單為 `paid`，以 `subscription.apply_paid`（R-22）恢復訂閱；沖帳讀取方
  （`settlement.py`）與平台後台的人工登記（`platform_api.mark_paid_manual`）共用。
  取消沖帳或出貨單沖回（`reopen`）時改回 `open`，訂閱由下一次每日排程依 Task 8 的規則判斷。
- 作廢：`void` 只改帳單（平台後台的人工作廢，營運公司的單據由會計處理）；`withdraw` 是系統作廢
  （停止訂閱時尚未開始的期間、恢復訂閱時過期的帳單，Task 10 修正回合 1 I-2），另排入平台工作
  `billing.reverse_operator_doc`（`issue.py`）在營運公司沖回出貨單與電子發票。
- 發票號碼：讀取時以營運公司出貨單的 `invoice_no` 為準（`invoice_nos`；查詢由 `issue.py` 以
  `register_invoice_lookup` 登記）；`einvoice_no` 欄位只是快取（計畫裁定 27）。
- `register_paid_check`：「從 `period_start` 開始的那一期已付帳單」的條件（`PaidTerms`）給 Task 8 的
  換期判斷（`install`，匯入時登記）：換期照帳單凍結的方案、週期、人數與期間套用。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import BigInteger, Column, DateTime, tuple_
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel, col, select

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem
from src.core.tax import add_tax
from src.modules.billing import mails, plans, subscription
from src.modules.billing.entity import CYCLE_LABELS, YEARLY, SubscriptionRow
from src.platform import events, jobs, platform_audit

OPEN = "open"
PAID = "paid"
VOID = "void"
STATUSES = (OPEN, PAID, VOID)
# 帳單狀態的白話名稱（「方案與帳單」的帳單清單照登）
STATUS_LABELS = {OPEN: "待付款", PAID: "已付款", VOID: "已作廢"}

NO_BANK_INSTRUCTIONS = "請洽客服取得匯款資訊"

# 平台稽核的動作
BILL_ISSUED = "billing.bill_issued"
BILL_PAID = "billing.bill_paid"
BILL_REOPENED = "billing.bill_reopened"
BILL_VOIDED = "billing.bill_voided"
PLAN_PRICE_MISSING = "billing.plan_price_missing"
ISSUE_FAILED = "billing.issue_failed"
STATUS_CHANGED = "billing.status_changed"
PERIOD_RENEWED = "billing.period_renewed"
OPERATOR_DOC_REVERSED = "billing.operator_doc_reversed"
OPERATOR_DOC_REVERSE_FAILED = "billing.operator_doc_reverse_failed"
# 平台工作：在營運公司沖回作廢帳單的出貨單（handler 在 `issue.py`）
REVERSE_OPERATOR_DOC = "billing.reverse_operator_doc"


def _ts(nullable: bool = True) -> Column:  # type: ignore[type-arg]
    return Column(DateTime(timezone=True), nullable=nullable)


class BillRow(SQLModel, table=True):
    __tablename__ = "billing_bill"

    id: uuid.UUID = Field(primary_key=True)
    company_id: uuid.UUID
    period_start: date
    period_end: date
    plan_code: str
    cycle: str
    extra_seats: int = 0
    lines: list[dict[str, Any]] = Field(sa_column=Column(JSONB, nullable=False))
    amount_net: int
    tax: int
    total: int
    status: str = OPEN
    due_date: date
    paid_at: datetime | None = Field(default=None, sa_column=_ts())
    payment_ref: str | None = None
    einvoice_no: str | None = None
    operator_company_id: uuid.UUID
    operator_order_id: uuid.UUID | None = None
    operator_sales_doc_id: uuid.UUID | None = None
    settlement_event_id: int | None = Field(default=None, sa_type=BigInteger)  # type: ignore[call-overload]
    issued_at: datetime = Field(sa_column=_ts(nullable=False))
    voided_at: datetime | None = Field(default=None, sa_column=_ts())
    voided_reason: str | None = None
    updated_at: datetime = Field(sa_column=_ts(nullable=False))


# --- 金額 ------------------------------------------------------------------------------


@dataclass(frozen=True)
class QuoteLine:
    code: str
    label: str
    qty: int
    unit_price: int

    @property
    def amount(self) -> int:
        return self.qty * self.unit_price


@dataclass(frozen=True)
class Quote:
    """一期帳單的內容（`issue.py` 依此在營運公司開訂單）。"""

    company_id: uuid.UUID
    period_start: date
    period_end: date
    plan_code: str
    plan_name: str
    cycle: str
    extra_seats: int
    lines: list[QuoteLine]
    amount_net: int
    tax: int
    total: int

    def lines_out(self) -> list[dict[str, Any]]:
        return [
            {"label": x.label, "qty": x.qty, "unit_price": x.unit_price, "amount": x.amount}
            for x in self.lines
        ]


def plan_item_code(plan_code: str, cycle: str) -> str:
    return f"PLAN-{plan_code}-{cycle}"


def seat_item_code(cycle: str) -> str:
    return f"SEAT-{cycle}"


def quote(db: Session, row: SubscriptionRow, period_start: date) -> Quote | None:
    """依訂閱（含 `pending_*`）計算這一期的帳單；方案不存在或價格為 0（加購人數的單價為 0 而
    有加購）時 None（計畫裁定 21：價格為 0 不能開帳單）。"""
    plan_code, cycle, seats, period_end = subscription.bill_terms(row, period_start)
    plan = plans.get(db, plan_code)
    if plan is None:
        return None
    yearly = cycle == YEARLY
    price = plan.yearly_price if yearly else plan.monthly_price
    seat_price = plan.extra_seat_yearly_price if yearly else plan.extra_seat_monthly_price
    if price <= 0 or (seats > 0 and seat_price <= 0):
        return None
    label = CYCLE_LABELS[cycle]
    plan_label = f"星軌 ERP {plan.name}（{label}）"
    lines = [QuoteLine(plan_item_code(plan.code, cycle), plan_label, 1, price)]
    if seats > 0:
        seat_label = f"星軌 ERP 加購人數（{label}）"
        lines.append(QuoteLine(seat_item_code(cycle), seat_label, seats, seat_price))
    net, tax, total = add_tax(sum(x.amount for x in lines), "taxable")
    return Quote(
        company_id=row.company_id,
        period_start=period_start,
        period_end=period_end,
        plan_code=plan.code,
        plan_name=plan.name,
        cycle=cycle,
        extra_seats=seats,
        lines=lines,
        amount_net=net,
        tax=tax,
        total=total,
    )


def new_bill(
    q: Quote,
    *,
    bill_id: uuid.UUID,
    operator_company_id: uuid.UUID,
    order_id: uuid.UUID | None,
    sales_doc_id: uuid.UUID | None,
    now: datetime,
) -> BillRow:
    return BillRow(
        id=bill_id,
        company_id=q.company_id,
        period_start=q.period_start,
        period_end=q.period_end,
        plan_code=q.plan_code,
        cycle=q.cycle,
        extra_seats=q.extra_seats,
        lines=q.lines_out(),
        amount_net=q.amount_net,
        tax=q.tax,
        total=q.total,
        status=OPEN,
        due_date=q.period_start,
        operator_company_id=operator_company_id,
        operator_order_id=order_id,
        operator_sales_doc_id=sales_doc_id,
        issued_at=now,
        updated_at=now,
    )


# --- 查詢 ------------------------------------------------------------------------------


def current(db: Session, company_id: uuid.UUID, period_start: date) -> BillRow | None:
    """這一期未作廢的帳單（每一期最多一張）。"""
    return db.exec(
        select(BillRow).where(
            BillRow.company_id == company_id,
            BillRow.period_start == period_start,
            BillRow.status != VOID,
        )
    ).first()


def of_company(db: Session, company_id: uuid.UUID) -> list[BillRow]:
    return list(
        db.exec(
            select(BillRow)
            .where(BillRow.company_id == company_id)
            .order_by(col(BillRow.period_start).desc(), col(BillRow.issued_at).desc())
        ).all()
    )


def search(
    db: Session,
    *,
    company_id: uuid.UUID | None = None,
    status: str | None = None,
    limit: int | None = None,
    before: tuple[datetime, uuid.UUID] | None = None,
) -> list[BillRow]:
    """帳單，開立時間新到舊；`before` 是分頁位置（上一頁最後一張的 `(issued_at, id)`）。"""
    stmt = select(BillRow)
    if company_id is not None:
        stmt = stmt.where(BillRow.company_id == company_id)
    if status is not None:
        stmt = stmt.where(BillRow.status == status)
    if before is not None:
        stmt = stmt.where(tuple_(col(BillRow.issued_at), col(BillRow.id)) < tuple_(*before))
    stmt = stmt.order_by(col(BillRow.issued_at).desc(), col(BillRow.id).desc())
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(db.exec(stmt).all())


def by_sales_doc(db: Session, operator_company_id: uuid.UUID, doc_id: uuid.UUID) -> BillRow | None:
    """營運公司的出貨單對到的帳單（作廢的不算）。"""
    return db.exec(
        select(BillRow).where(
            BillRow.operator_company_id == operator_company_id,
            BillRow.operator_sales_doc_id == doc_id,
            BillRow.status != VOID,
        )
    ).first()


def lock(db: Session, bill_id: uuid.UUID) -> BillRow | None:
    return db.get(BillRow, bill_id, with_for_update=True, populate_existing=True)


def lock_open(db: Session, company_id: uuid.UUID) -> list[BillRow]:
    """依 `period_start` 鎖住公司未付的帳單並回傳。鎖序一律「帳單 → 訂閱」（與 `pay` 相同）：
    停止、恢復訂閱與每日排程的狀態轉換在鎖訂閱之前先呼叫，免得與沖帳互相等待而死結。
    正在付款的帳單會等付款提交，提交後已付，不在回傳之中。"""
    stmt = select(BillRow).where(BillRow.company_id == company_id, BillRow.status == OPEN)
    return _locked_rows(db, stmt)


def lock_all(db: Session, company_id: uuid.UUID) -> list[BillRow]:
    """依 `period_start` 鎖住公司的全部帳單並回傳（統一編號釋出判斷有沒有已付帳單之前）。"""
    return _locked_rows(db, select(BillRow).where(BillRow.company_id == company_id))


def _locked_rows(db: Session, stmt: Any) -> list[BillRow]:
    stmt = stmt.order_by(col(BillRow.period_start), col(BillRow.id)).with_for_update()
    return list(db.exec(stmt.execution_options(populate_existing=True)).all())


def missing() -> Problem:
    return Problem(404, "bill_missing", "找不到這張帳單")


def parse_id(value: object) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except ValueError:
        raise missing() from None


def paid_for(
    db: Session, company_id: uuid.UUID, period_start: datetime
) -> subscription.PaidTerms | None:
    """從 `period_start`（台北日期）開始的那一期已付帳單凍結的條件（Task 8 的換期判斷；
    `subscription.register_paid_check`）。"""
    row = db.exec(
        select(BillRow).where(
            BillRow.company_id == company_id,
            BillRow.period_start == subscription.taipei_date(period_start),
            BillRow.status == PAID,
        )
    ).first()
    if row is None:
        return None
    return subscription.PaidTerms(
        row.period_start, row.period_end, row.plan_code, row.cycle, row.extra_seats
    )


def open_bill(db: Session, company_id: uuid.UUID) -> BillRow | None:
    """公司待付款（未付、未作廢）的帳單；一家公司同時最多一張（Task 9 I-1）。"""
    return db.exec(
        select(BillRow)
        .where(BillRow.company_id == company_id, BillRow.status == OPEN)
        .order_by(col(BillRow.period_start))
    ).first()


# --- 發票號碼 --------------------------------------------------------------------------

# (db, 營運公司, 出貨單 ids) → {出貨單 id: 發票號碼 | None}；由 `issue.py` 登記（只有它 import
# 子專案 2），平台後台與公司端讀取時不必 import 業務模組
InvoiceLookup = Callable[[Session, uuid.UUID, list[uuid.UUID]], dict[uuid.UUID, str | None]]
_INVOICE_LOOKUP: list[InvoiceLookup] = []


def register_invoice_lookup(fn: InvoiceLookup) -> None:
    _INVOICE_LOOKUP[:] = [fn]


def invoice_nos(db: Session, rows: list[BillRow]) -> dict[uuid.UUID, str | None]:
    """每張帳單目前的發票號碼：以營運公司出貨單為準，查不到時用快取欄位。"""
    out = {r.id: r.einvoice_no for r in rows}
    if not _INVOICE_LOOKUP:
        return out
    by_operator: dict[uuid.UUID, list[BillRow]] = {}
    for r in rows:
        if r.operator_sales_doc_id is not None:
            by_operator.setdefault(r.operator_company_id, []).append(r)
    for operator, group in by_operator.items():
        found = _INVOICE_LOOKUP[0](db, operator, [r.operator_sales_doc_id for r in group])  # type: ignore[misc]
        for r in group:
            number = found.get(r.operator_sales_doc_id)  # type: ignore[arg-type]
            if number is not None:
                out[r.id] = number
    return out


def refresh_invoice_no(db: Session, row: BillRow) -> None:
    """把出貨單目前的發票號碼寫回快取欄位（沖帳讀取方處理時順手更新）。"""
    number = invoice_nos(db, [row]).get(row.id)
    if number != row.einvoice_no:
        row.einvoice_no = number


# --- 輸出 ------------------------------------------------------------------------------


def _day(value: date) -> str:
    return value.strftime("%Y/%m/%d")


def last_day(row: BillRow) -> date:
    """期間的最後一天（`period_end` 不含）。"""
    return row.period_end - timedelta(days=1)


def bill_out(row: BillRow, *, plan_name: str | None, einvoice_no: str | None) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "company_id": str(row.company_id),
        "period_start": row.period_start.isoformat(),
        "period_end": row.period_end.isoformat(),
        "plan_code": row.plan_code,
        "plan_name": plan_name,
        "cycle": row.cycle,
        "extra_seats": row.extra_seats,
        "lines": row.lines,
        "amount_net": row.amount_net,
        "tax": row.tax,
        "total": row.total,
        "status": row.status,
        "due_date": row.due_date.isoformat(),
        "paid_at": clock.iso(row.paid_at) if row.paid_at is not None else None,
        "payment_ref": row.payment_ref,
        "einvoice_no": einvoice_no,
        "issued_at": clock.iso(row.issued_at),
        "voided_reason": row.voided_reason,
    }


def plan_names(db: Session, rows: list[BillRow]) -> dict[str, str]:
    out: dict[str, str] = {}
    for code in {r.plan_code for r in rows}:
        plan = plans.get(db, code)
        if plan is not None:
            out[code] = plan.name
    return out


def mail_text(bill: BillRow, plan_name: str, company: str, settings: Settings) -> tuple[str, str]:
    """帳單信的 `(主旨, 內文)`：金額、繳費方式與到期日。繳費方式取 `app.billing.bank_instructions`，
    沒有設定時請客戶洽客服。"""
    pay = settings.app.billing.bank_instructions.strip() or NO_BANK_INSTRUCTIONS
    cycle = CYCLE_LABELS[bill.cycle]
    subject = f"帳單已開立：{plan_name}（{cycle}）{bill.total:,} 元"
    items = "\n".join(
        f"- {x['label']} × {x['qty']}：{x['amount']:,} 元（未稅）" for x in bill.lines
    )
    text_ = (
        f"的訂閱費帳單已開立。\n\n"
        f"期間：{_day(bill.period_start)} 至 {_day(last_day(bill))}\n"
        f"{items}\n"
        f"未稅 {bill.amount_net:,} 元，營業稅 {bill.tax:,} 元，合計 {bill.total:,} 元\n"
        f"繳費期限：{_day(bill.due_date)}\n"
        f"繳費方式：{pay}\n\n"
        f"電子發票開立後可以在『方案與帳單』下載。{mails.NEXT_STEP}查看帳單"
    )
    return subject, mails.body(company, text_)


# --- 已付、取消沖帳、作廢 ----------------------------------------------------------------


def _record_moves(
    db: Session,
    row: SubscriptionRow,
    moved: tuple[str, str] | None,
    now: datetime,
    operator_id: uuid.UUID | None,
) -> None:
    if moved is None:
        return
    before, after = moved
    if after == subscription.RENEWED:
        action, detail = PERIOD_RENEWED, {"plan_code": row.plan_code, "cycle": row.cycle}
    else:
        action, detail = STATUS_CHANGED, {"from": before, "to": after}
    platform_audit.record(
        db, action=action, company_id=row.company_id, operator_id=operator_id, detail=detail, at=now
    )


def pay(
    db: Session,
    bill: BillRow,
    *,
    payment_ref: str | None,
    now: datetime,
    source: str,
    operator_id: uuid.UUID | None = None,
    event_id: int | None = None,
) -> bool:
    """`bill`（已加鎖）改為已付並恢復訂閱（`subscription.apply_paid`），寫平台稽核；回傳是否改了。
    沖帳事件（`event_id`）比已處理的舊時不處理；已付或已作廢的帳單不再改（呼叫端決定是否 409）。"""
    if event_id is not None:
        if bill.settlement_event_id is not None and event_id <= bill.settlement_event_id:
            return False
        bill.settlement_event_id = event_id
    if bill.status != OPEN:
        db.add(bill)
        return False
    bill.status = PAID
    bill.paid_at = now
    bill.payment_ref = payment_ref
    bill.updated_at = now
    db.add(bill)
    platform_audit.record(
        db,
        action=BILL_PAID,
        company_id=bill.company_id,
        operator_id=operator_id,
        detail={"bill_id": str(bill.id), "source": source, "total": bill.total},
        at=now,
    )
    row = subscription.lock(db, bill.company_id)
    if row is not None:
        moved = subscription.apply_paid(
            row,
            period_start=bill.period_start,
            period_end=bill.period_end,
            plan_code=bill.plan_code,
            cycle=bill.cycle,
            extra_seats=bill.extra_seats,
            now=now,
        )
        if moved is not None:
            db.add(row)
            # 停用中付款恢復：事件讀取方的暫停與延後的工作一併解除（Task 10、m-6）
            events.resume_company(db, bill.company_id, now)
        _record_moves(db, row, moved, now, operator_id)
    db.flush()
    return True


def reopen(db: Session, bill: BillRow, *, event_id: int, now: datetime) -> bool:
    """取消沖帳或出貨單沖回：已付的帳單（已加鎖）改回 `open`。訂閱不在這裡改，由下一次每日
    排程依 Task 8 的規則判斷（本期結束未付 → 逾期 → 唯讀）。"""
    if bill.settlement_event_id is not None and event_id <= bill.settlement_event_id:
        return False
    bill.settlement_event_id = event_id
    changed = bill.status == PAID
    if changed:
        bill.status = OPEN
        bill.paid_at = None
        bill.payment_ref = None
        bill.updated_at = now
        platform_audit.record(
            db,
            action=BILL_REOPENED,
            company_id=bill.company_id,
            detail={"bill_id": str(bill.id), "event_id": event_id},
            at=now,
        )
    db.add(bill)
    db.flush()
    return changed


def bill_status_problem(row: BillRow, verb: str) -> Problem:
    label = {OPEN: "未付", PAID: "已付", VOID: "已作廢"}[row.status]
    return Problem(
        409,
        "bill_status",
        f"這張帳單{label}，不能{verb}",
        detail={"status": row.status},
    )


def void(
    db: Session, bill: BillRow, *, reason: str, now: datetime, operator_id: uuid.UUID | None
) -> None:
    """作廢未付的帳單（已加鎖）；已付或已作廢 409 `bill_status`。營運公司的訂單與出貨單不在
    這裡處理：平台後台的人工作廢由我們的會計依一般流程處理，系統作廢見 `withdraw`。
    `operator_id` 為 None 時是系統作廢。"""
    if bill.status != OPEN:
        raise bill_status_problem(bill, "作廢")
    bill.status = VOID
    bill.voided_at = now
    bill.voided_reason = reason
    bill.updated_at = now
    db.add(bill)
    platform_audit.record(
        db,
        action=BILL_VOIDED,
        company_id=bill.company_id,
        operator_id=operator_id,
        detail={"bill_id": str(bill.id)},
        at=now,
    )
    db.flush()


def withdraw(db: Session, bill: BillRow, *, reason: str, now: datetime) -> None:
    """系統作廢未付的帳單（已加鎖）：`void` 之後排入平台工作 `billing.reverse_operator_doc`
    （`reverse:{帳單}`），在營運公司沖回出貨單：還沒開發票時作廢出貨單與訂單（撤回發票請求），
    已開發票時開銷貨退回單，發票依子專案 4 的一般流程作廢或開折讓。"""
    void(db, bill, reason=reason, now=now, operator_id=None)
    if bill.operator_sales_doc_id is not None:
        jobs.insert_job(
            db,
            REVERSE_OPERATOR_DOC,
            {"bill_id": str(bill.id)},
            company_id=None,
            dedup_key=f"reverse:{bill.id}",
            now=now,
        )


def withdraw_open(
    db: Session,
    company_id: uuid.UUID,
    *,
    reason: str,
    now: datetime,
    since: date | None = None,
    before: date | None = None,
) -> list[uuid.UUID]:
    """系統作廢公司未付的帳單（`period_start >= since`、`< before`），回傳作廢的帳單 id。"""
    stmt = select(BillRow).where(BillRow.company_id == company_id, BillRow.status == OPEN)
    if since is not None:
        stmt = stmt.where(BillRow.period_start >= since)
    if before is not None:
        stmt = stmt.where(BillRow.period_start < before)
    rows = _locked_rows(db, stmt)
    for row in rows:
        withdraw(db, row, reason=reason, now=now)
    return [r.id for r in rows]


def install() -> None:
    """登記 Task 8 換期判斷的「下一期已付」查詢（匯入時執行）。"""
    subscription.register_paid_check(paid_for)


install()
