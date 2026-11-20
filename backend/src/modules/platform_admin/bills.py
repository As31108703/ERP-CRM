"""帳單操作（billing、admin）：開立、登記收款、作廢與清單。全部透過 `billing.platform_api`
（不 import `billing.issue`、`billing.settlement`，preflight R-22）：開立只排入工作；人工登記收款與
沖帳讀取方共用 `bills.pay`（內含 `subscription.apply_paid`）。`platform_api` 自己寫入帳單的
平台稽核（`billing.issue_requested`、`billing.bill_paid`、`billing.bill_voided`）。"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core.problem import Problem, ensure
from src.modules.billing import platform_api
from src.modules.platform_admin import companies


def list_bills(
    db: Session,
    *,
    company_id: str | None,
    status: str | None,
    cursor: str | None,
    limit: int | None,
) -> dict[str, Any]:
    """`GET /bills?company_id=&status=&cursor=&limit=`：開立時間新到舊，每頁 `limit`（1–100，
    預設 50）張，分頁方式與公司清單相同。每張另帶公司名稱與狀態的白話名稱，並回傳狀態篩選的選項。"""
    size = companies.DEFAULT_LIMIT if limit is None else limit
    ensure(
        1 <= size <= companies.MAX_LIMIT,
        422,
        "payload_invalid",
        f"每頁筆數需為 1 到 {companies.MAX_LIMIT}",
    )
    company = companies.parse_company_id(company_id) if company_id else None
    before = companies.decode_cursor(cursor) if cursor else None
    items, after = platform_api.bills_page(
        db, company_id=company, status=status or None, limit=size, before=before
    )
    next_cursor = companies.encode_cursor(*after) if after is not None else None
    names = _company_names(db, {i["company_id"] for i in items})
    return {
        "items": [{**i, "company_name": names.get(i["company_id"])} for i in items],
        "next_cursor": next_cursor,
        "status_options": platform_api.status_options(),
    }


_NAMES = text("SELECT id, company_name FROM workspace WHERE id = ANY(:ids)")


def _company_names(db: Session, ids: set[str]) -> dict[str, str]:
    """帳單所屬公司的名稱（公司的身分，與公司清單相同）。"""
    if not ids:
        return {}
    rows = db.execute(_NAMES, {"ids": [uuid.UUID(i) for i in ids]})
    return {str(r.id): r.company_name for r in rows}


def issue(db: Session, body: dict[str, Any], operator_id: uuid.UUID) -> uuid.UUID:
    """`POST /bills/issue {company_id}`：排入下一張帳單的開立工作。"""
    raw = body.get("company_id")
    if not isinstance(raw, str):
        raise Problem(422, "payload_invalid", "請選擇公司")
    company_id = companies.parse_company_id(raw)
    companies.ensure_exists(db, company_id)
    platform_api.request_issue(db, company_id, operator_id)
    return company_id


def _bill_id(raw: object) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        raise Problem(404, "bill_missing", "找不到這張帳單") from None


def mark_paid(db: Session, bill_id: object, body: dict[str, Any], operator_id: uuid.UUID) -> None:
    """`POST /bills/{id}/mark-paid {payment_ref}`：人工登記收款（效果與沖帳相同）。"""
    platform_api.mark_paid_manual(db, _bill_id(bill_id), body.get("payment_ref"), operator_id)  # type: ignore[arg-type]


def void(db: Session, bill_id: object, body: dict[str, Any], operator_id: uuid.UUID) -> str:
    """`POST /bills/{id}/void {reason}`：作廢未付的帳單；回傳畫面要提示的營運公司處理方式。"""
    platform_api.void_bill(db, _bill_id(bill_id), body.get("reason"), operator_id)  # type: ignore[arg-type]
    return platform_api.VOID_HINT
