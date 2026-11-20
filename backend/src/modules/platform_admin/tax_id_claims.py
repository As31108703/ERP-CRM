"""平台後台的統一編號申請（子專案 6 計畫裁定 17，SP1 交接；admin）。

- `GET /tax-id-claims?status=`：申請清單（申請人的 email 是聯絡用，只有 admin 看得到）與目前
  持有這個統一編號的公司（名稱、建立時間、訂閱狀態、是否付過費）；
- `POST /tax-id-claims/{id}/release {confirm_tax_id}`（reauth）：**效果不可逆**，要再輸入一次
  統一編號確認（不符 422 `confirmation_required`）。持有的公司曾有 `paid` 帳單（或是營運公司）時
  409 `tax_id_release_blocked`；否則該公司 `tax_id_released_at = now`（申請人可以用這個統一編號
  建立公司）、訂閱轉 `suspended`（`tax_id_released`，`purge_after` 為 90 天後，仍可登入、查詢與
  匯出），未付的帳單一併系統作廢（`bills.withdraw_open`，營運公司的出貨單與發票由背景工作沖回），
  申請轉 `released`，提交後寄信通知該公司的 owner 與申請人；
- `POST /tax-id-claims/{id}/reject {}`（不收任何參數）：申請轉 `rejected`，通知申請人。

申請不存在 404 `tax_id_claim_missing`；不是處理中 409 `tax_id_claim_closed`。平台稽核只記 id 與
狀態（由路由的 `_write` 寫入），不記 email 或說明。
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.auth import service as auth_service
from src.modules.billing import bills, subscription
from src.platform import permissions

OPEN = "open"
RELEASED = "released"
REJECTED = "rejected"
STATUSES = (OPEN, RELEASED, REJECTED)
STATUS_LABELS = {OPEN: "處理中", RELEASED: "已釋出", REJECTED: "已駁回"}
BLOCKED_MESSAGE = "這家公司已付費，不能直接釋出，請依事故流程處理"
VOID_REASON = "統一編號已釋出"
LIST_LIMIT = 200

_LIST = """
SELECT c.id, c.tax_id, c.note, c.status, c.created_at, c.decided_at, a.email AS claimant_email,
       w.id AS company_id, w.company_name, w.created_at AS company_created_at,
       s.status AS subscription_status,
       EXISTS (SELECT 1 FROM billing_bill b WHERE b.company_id = w.id AND b.status = 'paid')
         AS paid
FROM tax_id_claim c
JOIN account a ON a.id = c.claimant_account_id
LEFT JOIN workspace w ON w.tax_id = c.tax_id AND w.tax_id_released_at IS NULL
LEFT JOIN billing_subscription s ON s.company_id = w.id
{where}
ORDER BY c.created_at DESC, c.id DESC
LIMIT :limit
"""


def missing() -> Problem:
    return Problem(404, "tax_id_claim_missing", "找不到這筆申請")


def list_claims(db: Session, status: str | None) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": LIST_LIMIT}
    where = ""
    if status:
        ensure(status in STATUSES, 422, "payload_invalid", "狀態不正確")
        where, params["status"] = "WHERE c.status = :status", status
    rows = db.execute(text(_LIST.format(where=where)), params)
    items = [
        {
            "id": r.id,
            "tax_id": r.tax_id,
            "note": r.note,
            "status": r.status,
            "status_label": STATUS_LABELS[r.status],
            "created_at": clock.iso(r.created_at),
            "decided_at": clock.iso(r.decided_at) if r.decided_at is not None else None,
            # 還能釋出或駁回（處理中）；畫面依此顯示操作，不比對狀態代碼
            "can_decide": r.status == OPEN,
            "claimant_email": r.claimant_email,
            "holder": (
                {
                    "company_id": str(r.company_id),
                    "name": r.company_name,
                    "created_at": clock.iso(r.company_created_at),
                    "subscription_status": r.subscription_status,
                    "subscription_status_label": (
                        subscription.STATUS_LABELS.get(r.subscription_status, r.subscription_status)
                        if r.subscription_status is not None
                        else None
                    ),
                    "paid": bool(r.paid),
                }
                if r.company_id is not None
                else None
            ),
        }
        for r in rows
    ]
    return {
        "items": items,
        "status_options": [{"value": s, "label": STATUS_LABELS[s]} for s in STATUSES],
        # 畫面預設的篩選：處理中的申請
        "default_status": OPEN,
    }


def _parse_id(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        raise missing()
    return int(raw)


def _lock(db: Session, raw_id: str) -> Any:
    row = db.execute(
        text(
            "SELECT c.id, c.tax_id, c.status, a.email AS claimant_email FROM tax_id_claim c "
            "JOIN account a ON a.id = c.claimant_account_id WHERE c.id = :id FOR UPDATE OF c"
        ),
        {"id": _parse_id(raw_id)},
    ).first()
    if row is None:
        raise missing()
    if row.status != OPEN:
        raise Problem(409, "tax_id_claim_closed", "這筆申請已經處理過了")
    return row


def _decide(db: Session, claim_id: int, status: str, operator_id: uuid.UUID, now: datetime) -> None:
    db.execute(
        text(
            "UPDATE tax_id_claim SET status = :s, decided_by = :op, decided_at = :now "
            "WHERE id = :id"
        ),
        {"s": status, "op": operator_id, "now": now, "id": claim_id},
    )


def _holder_mail(name: str, tax_id: str, purge_after: datetime | None) -> tuple[str, str]:
    until = (
        f"{subscription.taipei_date(purge_after).isoformat()} 之後會刪除這家公司的全部資料，"
        if purge_after is not None
        else ""
    )
    return (
        "公司的統一編號已釋出，公司已暫停使用",
        f"{auth_service.MAIL_GREETING}\n\n"
        f"「{name}」（統一編號 {tax_id}）的統一編號，經我們核對公司登記資料後，已釋出給登記的"
        f"公司使用。這家公司已暫停使用，目前只能登入查詢與匯出資料；{until}"
        "請盡快下載完整資料匯出包並妥善保存。\n\n如有疑問，請直接回覆這封信與我們聯絡。\n",
    )


def _claimant_mail(tax_id: str, released: bool) -> tuple[str, str]:
    if released:
        return (
            "統一編號申請結果：已釋出",
            f"{auth_service.MAIL_GREETING}\n\n你申請的統一編號 {tax_id} 已經釋出，"
            "現在可以登入並用這個統一編號建立公司。\n",
        )
    return (
        "統一編號申請結果",
        f"{auth_service.MAIL_GREETING}\n\n你申請的統一編號 {tax_id} 經我們核對後，目前無法釋出。"
        "如有疑問，請直接回覆這封信與我們聯絡。\n",
    )


def release(
    db: Session,
    settings: Settings,
    operator_id: uuid.UUID,
    raw_id: str,
    body: dict[str, Any],
    now: datetime,
    mails: list[tuple[str, str, str]],
) -> tuple[dict[str, Any], uuid.UUID | None]:
    """釋出統一編號（見模組說明），回傳 (平台稽核的 detail, 受影響的公司)。鎖的順序：申請 →
    公司列 → 訂閱列。"""
    ensure(set(body) <= {"confirm_tax_id"}, 422, "payload_invalid", "參數不符")
    claim = _lock(db, raw_id)
    if body.get("confirm_tax_id") != claim.tax_id:
        raise Problem(
            422,
            "confirmation_required",
            "釋出後原公司會暫停使用並在 90 天後刪除，無法復原。請再輸入一次這個統一編號確認",
        )
    holder = db.execute(
        text(
            "SELECT id, company_name FROM workspace "
            "WHERE tax_id = :t AND tax_id_released_at IS NULL FOR UPDATE"
        ),
        {"t": claim.tax_id},
    ).first()
    detail: dict[str, Any] = {"claim_id": claim.id, "suspended": False}
    company_id: uuid.UUID | None = None
    if holder is not None:
        company_id = holder.id
        paid = db.execute(
            text("SELECT 1 FROM billing_bill WHERE company_id = :c AND status = 'paid' LIMIT 1"),
            {"c": holder.id},
        ).first()
        if paid is not None or subscription.is_operator(settings, holder.id):
            raise Problem(409, "tax_id_release_blocked", BLOCKED_MESSAGE)
        db.execute(
            text("UPDATE workspace SET tax_id_released_at = :now WHERE id = :c"),
            {"now": now, "c": holder.id},
        )
        # 未付的帳單一併系統作廢（與退訂相同的路徑：作廢帳單並排入營運公司沖回出貨單，已開的
        # 發票依一般流程作廢或折讓），免得之後收到一家即將刪除的公司的款項。鎖的順序與收款相同：
        # 帳單 → 訂閱
        voided = bills.withdraw_open(db, holder.id, reason=VOID_REASON, now=now)
        if voided:
            detail["voided_bills"] = [str(b) for b in voided]
        row = subscription.lock(db, holder.id)
        purge_after = None
        if row is not None:
            before, after = subscription.release_tax_id(row, now)
            db.add(row)
            db.flush()
            purge_after = row.purge_after
            detail.update({"suspended": True, "from": before, "to": after})
        for email in permissions.owner_emails(db, holder.id):
            mails.append((email, *_holder_mail(holder.company_name, claim.tax_id, purge_after)))
    _decide(db, claim.id, RELEASED, operator_id, now)
    mails.append((claim.claimant_email, *_claimant_mail(claim.tax_id, released=True)))
    return detail, company_id


def reject(
    db: Session,
    operator_id: uuid.UUID,
    raw_id: str,
    body: dict[str, Any],
    now: datetime,
    mails: list[tuple[str, str, str]],
) -> dict[str, Any]:
    """駁回申請（不收任何參數），通知申請人；回傳平台稽核的 detail。"""
    ensure(not body, 422, "payload_invalid", "參數不符")
    claim = _lock(db, raw_id)
    _decide(db, claim.id, REJECTED, operator_id, now)
    mails.append((claim.claimant_email, *_claimant_mail(claim.tax_id, released=False)))
    return {"claim_id": claim.id}
