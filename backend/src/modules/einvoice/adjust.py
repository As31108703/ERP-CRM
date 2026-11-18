"""作廢、註銷與折讓的判斷規則（細部設計 §5.6「作廢、註銷與折讓的選擇」；Task 5）。

規則集中在這個檔案：「跨期只能折讓、不能作廢」尚待查證（§10 待查證第 3 點），查證後只改這裡。

- `can_void(db, inv, now)`：發票是 `issued|stored`、沒有有效的折讓、而且作廢日（臺灣日期）與
  發票在同一期（雙月期）才能作廢；公司按月申報營業稅（`vat_cycle == "monthly"`）時另需同一個月。
  公司沒有啟用會計時視為按雙月申報（裁定 R-28：`accounting.settings.get` 沒有設定列會拋錯）。
  這個規則也用在註銷重開。日期部分是 `void_window_open`，作廢工作送出前也以它再檢查一次。
- `remaining_allowable(db, inv)`：發票含稅總額減去仍然有效的折讓（作廢、撤回的不算；被退件的不算，
  但沒有確定結果、可能已經開出的 `rejected` + `needs_query` 仍然算，寧可少折讓也不超過）。
- `decide(db, inv, adjustment_total, now)`：本次調整等於剩餘可折讓額、而且可以作廢 → `void`；
  否則 `allowance`。
- `allowance_void_problem(db, row)`：折讓作廢的期別規則（SP4 最終審查 I-2）。公司有啟用會計、
  折讓日期（`issued_at` 的臺灣日期）所屬的營業稅期已申報時不能作廢（作廢會讓已申報 401 的退回
  及折讓變少），回 409 `vat_period_filed` 的 `Problem`；以共享鎖讀期別列，標記已申報會等這筆
  作廢結束。發票的作廢由 `void_window_open` 限制在同一期，不會遇到已申報的期別。
"""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import func, or_
from sqlmodel import Session, select

from src.core.problem import Problem
from src.modules.einvoice.entity import EinvoiceAllowanceRow, EinvoiceRow
from src.modules.einvoice.periods import invoice_period, taipei_date
from src.platform.context import WorkspaceRow

VOIDABLE_STATUSES = ("issued", "stored")
MONTHLY = "monthly"
MSG_PREVIOUS_PERIOD = "這張發票是上一期的，不能作廢，系統會改開一張全額折讓單"
MSG_HAS_ALLOWANCE = "這張發票已經開過折讓單，不能再作廢，請改開折讓單"
MSG_NOT_ISSUED = "這張發票目前不是已開立的狀態，不能作廢"
MSG_USE_RETURN = (
    "這張發票來自出貨單 {doc_no}。要退貨請在出貨單開銷貨退回單；內容填錯請用『註銷重開』"
)
MSG_DEPOSIT_APPLIED = "這張訂金發票已經扣抵到出貨發票，不能作廢；請改開折讓單"
MSG_ALLOWANCE_VAT_FILED = (
    "這張折讓單屬於{label}，這一期的營業稅已經申報，作廢會改變已申報的金額；"
    "要作廢請先由記帳士重新開啟這一期"
)


@dataclass(frozen=True)
class VoidCheck:
    allowed: bool
    reason: str | None


def live_allowances_filter():  # type: ignore[no-untyped-def]
    """仍然有效（計入已折讓金額）的折讓：沒有作廢、沒有撤回，也不是確定沒有開出的退件。"""
    return (
        EinvoiceAllowanceRow.status.not_in(("voided", "withdrawn")),  # type: ignore[attr-defined]
        or_(
            EinvoiceAllowanceRow.status != "rejected",
            EinvoiceAllowanceRow.needs_query.is_(True),  # type: ignore[attr-defined]
        ),
    )


def allowed_total(db: Session, invoice_id: uuid.UUID) -> int:
    """發票上仍然有效的折讓含稅合計（元）。"""
    total = db.execute(
        select(func.coalesce(func.sum(EinvoiceAllowanceRow.total), 0)).where(
            EinvoiceAllowanceRow.invoice_id == invoice_id, *live_allowances_filter()
        )
    ).scalar_one()
    return int(total)


def remaining_allowable(db: Session, inv: EinvoiceRow) -> int:
    return inv.total_amount - allowed_total(db, inv.id)


def vat_cycle(db: Session, company_id: uuid.UUID) -> str:
    """公司的營業稅申報週期：有啟用會計時取會計設定的 `vat_cycle`，否則視為雙月（裁定 R-28）。"""
    company = db.get(WorkspaceRow, company_id)
    if company is None or "accounting" not in (company.modules or []):
        return "bimonthly"
    from src.modules.erp.accounting import settings as acc_settings

    return acc_settings.get(db, company_id).vat_cycle


def can_void(db: Session, inv: EinvoiceRow, now: datetime) -> VoidCheck:
    if inv.status not in VOIDABLE_STATUSES or inv.issued_at is None:
        return VoidCheck(False, MSG_NOT_ISSUED)
    if _has_live_allowance(db, inv.id):
        return VoidCheck(False, MSG_HAS_ALLOWANCE)
    if not void_window_open(db, inv, now):
        return VoidCheck(False, MSG_PREVIOUS_PERIOD)
    return VoidCheck(True, None)


def void_window_open(db: Session, inv: EinvoiceRow, now: datetime) -> bool:
    """`now`（臺灣日期）是否還在這張發票可以作廢的期間：同一期（雙月期），按月申報時另需同一個月。
    只看日期，不看狀態與折讓；`can_void` 與作廢工作送出前的檢查共用（修正回合 2 RM-1）。"""
    if inv.issued_at is None:
        return False
    today = taipei_date(now)
    issued_on = taipei_date(inv.issued_at)
    if invoice_period(today) != (inv.period or invoice_period(issued_on)):
        return False
    if vat_cycle(db, inv.company_id) == MONTHLY:
        return (today.year, today.month) == (issued_on.year, issued_on.month)
    return True


def _has_live_allowance(db: Session, invoice_id: uuid.UUID) -> bool:
    found = db.execute(
        select(EinvoiceAllowanceRow.id)
        .where(EinvoiceAllowanceRow.invoice_id == invoice_id, *live_allowances_filter())
        .limit(1)
    ).first()
    return found is not None


def decide(
    db: Session, inv: EinvoiceRow, adjustment_total: int, now: datetime
) -> Literal["void", "allowance"]:
    if adjustment_total == remaining_allowable(db, inv) and can_void(db, inv, now).allowed:
        return "void"
    return "allowance"


def allowance_void_problem(db: Session, row: EinvoiceAllowanceRow) -> Problem | None:
    """折讓所屬的營業稅期已申報時的 409 `vat_period_filed`（見模組說明）；可以作廢時回 None。"""
    if row.issued_at is None:
        return None
    company = db.get(WorkspaceRow, row.company_id)
    if company is None or "accounting" not in (company.modules or []):
        return None
    from src.modules.erp.accounting.vat import periods as vat_periods

    cycle = vat_cycle(db, row.company_id)
    period = vat_periods.period_of(taipei_date(row.issued_at), cycle)
    if not vat_periods.is_filed(db, row.company_id, period, lock=True):
        return None
    return Problem(
        409,
        "vat_period_filed",
        MSG_ALLOWANCE_VAT_FILED.format(label=vat_periods.label(period, cycle)),
        detail={"vat_period": period},
    )


def deposit_applied(db: Session, inv: EinvoiceRow) -> bool:
    """訂金發票已扣抵到出貨發票（裁定 R-30）：不能作廢、也不能註銷重開，只能折讓。"""
    if inv.request_kind != "deposit" or inv.request_id is None:
        return False
    from src.modules.erp.sales import api as sales_api

    return sales_api.deposit_applied_total(db, inv.company_id, inv.request_id) > 0
