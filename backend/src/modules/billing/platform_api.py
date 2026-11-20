"""平台管理後台（Task 11）使用的帳單介面。**不 import 任何業務模組**（也不 import
`billing.settlement`、`billing.issue`，preflight R-22、計畫裁定 23）：開立只排入工作，收款與
沖帳讀取方共用 `bills.pay`（內含 `subscription.apply_paid`）。

全部在呼叫端的交易內執行（`db`），由呼叫端提交；每個操作都寫平台稽核（`operator_id`）。

- `list_bills(db, *, company_id=None, status=None)`：帳單清單（發票號碼以營運公司出貨單為準）。
- `request_issue(db, company_id, operator_id)`：排入 `billing.issue_bill`（下一張帳單的期間，見
  `subscription.next_bill_start`）。同一期已有未作廢的帳單 409 `bill_exists`；暫停或已刪除的公司
  409 `subscription_status`。
- `mark_paid_manual(db, bill_id, payment_ref, operator_id)`：人工登記收款，效果與沖帳相同；
  只限未付的帳單（409 `bill_status`）。
- `void_bill(db, bill_id, reason, operator_id)`：作廢未付的帳單（已付或已作廢 409 `bill_status`）。
  營運公司的訂單與出貨單由我們的會計依一般流程作廢或開折讓（後台畫面提示）。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.billing import bills, subscription
from src.platform import platform_audit

ISSUE_REQUESTED = "billing.issue_requested"
TEXT_MAX = 200
VOID_HINT = "營運公司的訂單與出貨單不會自動作廢，請會計在營運公司依一般流程作廢出貨單或開立折讓"


def list_bills(
    db: Session, *, company_id: uuid.UUID | None = None, status: str | None = None
) -> list[dict[str, Any]]:
    return _out(db, _search(db, company_id, status, None, None))


def bills_page(
    db: Session,
    *,
    company_id: uuid.UUID | None = None,
    status: str | None = None,
    limit: int,
    before: tuple[datetime, uuid.UUID] | None = None,
) -> tuple[list[dict[str, Any]], tuple[datetime, uuid.UUID] | None]:
    """一頁帳單（開立時間新到舊），回傳 (帳單, 下一頁的位置)；`before` 是上一頁最後一張的
    `(issued_at, id)`，沒有下一頁時位置是 None。"""
    rows = _search(db, company_id, status, limit + 1, before)
    page = rows[:limit]
    after = (page[-1].issued_at, page[-1].id) if len(rows) > limit and page else None
    return _out(db, page), after


def _search(
    db: Session,
    company_id: uuid.UUID | None,
    status: str | None,
    limit: int | None,
    before: tuple[datetime, uuid.UUID] | None,
) -> list[bills.BillRow]:
    ensure(status is None or status in bills.STATUSES, 422, "payload_invalid", "帳單狀態不正確")
    return bills.search(db, company_id=company_id, status=status, limit=limit, before=before)


def _out(db: Session, rows: list[bills.BillRow]) -> list[dict[str, Any]]:
    names = bills.plan_names(db, rows)
    numbers = bills.invoice_nos(db, rows)
    return [
        {
            **bills.bill_out(r, plan_name=names.get(r.plan_code), einvoice_no=numbers.get(r.id)),
            # 帳單狀態的白話名稱（平台後台照登，前端不另外維護對照表）
            "status_label": bills.STATUS_LABELS.get(r.status, r.status),
        }
        for r in rows
    ]


def status_options() -> list[dict[str, str]]:
    """帳單狀態篩選的選項 `[{value, label}]`。"""
    return [{"value": s, "label": bills.STATUS_LABELS[s]} for s in bills.STATUSES]


def request_issue(db: Session, company_id: uuid.UUID, operator_id: uuid.UUID) -> None:
    now = clock.utcnow()
    row = subscription.lock(db, company_id)
    if row is None:
        raise subscription.no_subscription()
    start = subscription.next_bill_start(row, now)
    if start is None:
        raise Problem(409, "subscription_status", "這家公司目前暫停使用或已刪除，不能開立帳單")
    if bills.current(db, company_id, start) is not None:
        raise Problem(
            409,
            "bill_exists",
            f"{clock.slash_date(start)} 開始的這一期已經有帳單了；要重開請先作廢原本的帳單",
        )
    subscription.enqueue_bill(db, company_id, start, now, operator_id=operator_id, dedup=False)
    platform_audit.record(
        db,
        action=ISSUE_REQUESTED,
        company_id=company_id,
        operator_id=operator_id,
        detail={"period_start": start.isoformat()},
        at=now,
    )


def _text(value: object, message: str) -> str:
    ensure(
        isinstance(value, str) and value.strip() != "" and len(value.strip()) <= TEXT_MAX,
        422,
        "payload_invalid",
        message,
    )
    return value.strip()  # type: ignore[union-attr]


def _locked(db: Session, bill_id: object) -> bills.BillRow:
    row = bills.lock(db, bills.parse_id(bill_id))
    if row is None:
        raise bills.missing()
    return row


def mark_paid_manual(
    db: Session, bill_id: uuid.UUID, payment_ref: str, operator_id: uuid.UUID
) -> None:
    ref = _text(payment_ref, f"請填收款參考（例如匯款帳號後五碼），{TEXT_MAX} 字以內")
    row = _locked(db, bill_id)
    if row.status != bills.OPEN:
        raise bills.bill_status_problem(row, "登記收款")
    bills.refresh_invoice_no(db, row)
    bills.pay(
        db, row, payment_ref=ref, now=clock.utcnow(), source="manual", operator_id=operator_id
    )


def void_bill(db: Session, bill_id: uuid.UUID, reason: str, operator_id: uuid.UUID) -> None:
    text_ = _text(reason, f"請填作廢原因，{TEXT_MAX} 字以內")
    row = _locked(db, bill_id)
    bills.void(db, row, reason=text_, now=clock.utcnow(), operator_id=operator_id)
