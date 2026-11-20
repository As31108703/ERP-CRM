"""公司清單與公司的訂閱操作（細部設計 §5.5.7）。

**只查平台層資料表與聚合計數**：公司名稱與統一編號（公司的身分）、訂閱、有效成員數、各集合的筆數
（`limits_counted.usage`）、最後活動時間（該公司 `audit_log` 最新的 `at`，只取時間）與建立時間。
不回傳任何業務資料（客戶、商品、單據、帳務、發票）、成員 email 以外的個資或稽核內容；公司詳情
另外列出帳單（我們自己的帳務資料）與老闆的 email（聯絡用）。

搜尋 `q` 只是篩選畫面：統一編號只留數字後前綴相符，或公司名稱的子字串相符
（兩邊都以資料庫的 `lower()` 比較）；
不用於任何資料比對。

改方案、延長試用、停權與解除都在呼叫端的交易內鎖住訂閱列後執行（`billing.subscription`），
由呼叫端寫平台稽核並提交。
"""

import base64
import binascii
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.billing import platform_api, subscription
from src.modules.billing.entity import CYCLE_LABELS, CYCLES, STATUSES, SubscriptionRow
from src.platform import limits_counted, permissions

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
Q_MAX = 100
_NON_DIGIT = re.compile(r"\D")


def missing() -> Problem:
    return Problem(404, "company_missing", "找不到這家公司")


def parse_company_id(raw: object) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        raise missing() from None


def encode_cursor(created_at: datetime, row_id: uuid.UUID) -> str:
    # 微秒精度（`clock.iso` 只到毫秒，同一毫秒內建立的公司會被跳過）
    raw = f"{created_at.astimezone(UTC).isoformat()}|{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        at, company = base64.urlsafe_b64decode(padded.encode("ascii")).decode().split("|")
        instant = datetime.fromisoformat(at)
        if instant.tzinfo is None:
            raise ValueError
        return instant, uuid.UUID(company)
    except (ValueError, UnicodeError, binascii.Error):
        raise Problem(422, "payload_invalid", "分頁位置不正確，請重新查詢") from None


_LIST = """
SELECT w.id, w.company_name, w.tax_id, w.created_at,
       s.plan_code, s.status, s.read_only_reason, p.name AS plan_name
FROM workspace w
LEFT JOIN billing_subscription s ON s.company_id = w.id
LEFT JOIN billing_plan p ON p.code = s.plan_code
WHERE w.tax_id IS NOT NULL {filters}
ORDER BY w.created_at DESC, w.id DESC
LIMIT :limit
"""
# 一頁的公司一次查詢：有效成員數與最後活動時間（`audit_log (company_id, at DESC)` 索引）
_MEMBERS = text(
    "SELECT company_id, count(*) AS n FROM membership "
    "WHERE company_id = ANY(:ids) AND status = 'active' GROUP BY company_id"
)
# 每家公司一個 max（索引的最新一筆，不掃描整家公司的稽核紀錄）
_LAST_ACTIVITY = text(
    "SELECT i.id AS company_id, "
    "(SELECT max(a.at) FROM audit_log a WHERE a.company_id = i.id) AS at "
    "FROM unnest(CAST(:ids AS uuid[])) AS i(id)"
)


def _filters(
    q: str | None, status: str | None, cursor: str | None, single: uuid.UUID | None
) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if single is not None:
        clauses.append("w.id = :id")
        params["id"] = single
    if q is not None and q.strip():
        ensure(len(q) <= Q_MAX, 422, "payload_invalid", f"搜尋字詞最多 {Q_MAX} 個字")
        # 兩邊都以資料庫的 lower() 比較，規則一致
        needle = q.strip()
        digits = _NON_DIGIT.sub("", q)
        matches = ["strpos(lower(w.company_name), lower(:name)) > 0"]
        params["name"] = needle
        if digits:
            matches.append("strpos(w.tax_id, :digits) = 1")
            params["digits"] = digits
        clauses.append("(" + " OR ".join(matches) + ")")
    if status is not None and status != "":
        ensure(status in STATUSES, 422, "payload_invalid", "狀態不正確")
        clauses.append("s.status = :status")
        params["status"] = status
    if cursor:
        at, company_id = decode_cursor(cursor)
        clauses.append("(w.created_at, w.id) < (:cursor_at, :cursor_id)")
        params["cursor_at"], params["cursor_id"] = at, company_id
    return "".join(f" AND {c}" for c in clauses), params


def _items(db: Session, rows: list[Any]) -> list[dict[str, Any]]:
    ids = [r.id for r in rows]
    if not ids:
        return []
    members = {r.company_id: int(r.n) for r in db.execute(_MEMBERS, {"ids": ids})}
    activity = {r.company_id: r.at for r in db.execute(_LAST_ACTIVITY, {"ids": ids})}
    usage = limits_counted.usage_many(db, ids)
    out = []
    for row in rows:
        status = row.status
        last = activity.get(row.id)
        out.append(
            {
                "id": str(row.id),
                "name": row.company_name,
                "tax_id": row.tax_id,
                "plan_code": row.plan_code,
                "plan_name": row.plan_name,
                "status": status,
                # 訂閱狀態的白話名稱（畫面照登）；沒有訂閱（未啟用方案與帳單）時 None
                "status_label": subscription.STATUS_LABELS.get(status, status) if status else None,
                "read_only_reason": (
                    subscription.read_only_reason(status, row.read_only_reason) if status else None
                ),
                "members": members.get(row.id, 0),
                "usage": usage[row.id],
                "last_activity_at": clock.iso(last) if last is not None else None,
                "created_at": clock.iso(row.created_at),
            }
        )
    return out


def list_companies(
    db: Session,
    *,
    q: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """`GET /companies`：建立時間新到舊，每頁 `limit`（1–100，預設 50）家。"""
    size = DEFAULT_LIMIT if limit is None else limit
    ensure(1 <= size <= MAX_LIMIT, 422, "payload_invalid", f"每頁筆數需為 1 到 {MAX_LIMIT}")
    filters, params = _filters(q, status, cursor, None)
    rows = db.execute(text(_LIST.format(filters=filters)), {**params, "limit": size + 1}).all()
    page = rows[:size]
    next_cursor = (
        encode_cursor(page[-1].created_at, page[-1].id) if len(rows) > size and page else None
    )
    return {
        "items": _items(db, list(page)),
        "next_cursor": next_cursor,
        "status_options": status_options(),
        "collections": collections(),
    }


def status_options() -> list[dict[str, str]]:
    """狀態篩選的選項 `[{value, label}]`（畫面照登）。"""
    return [{"value": s, "label": subscription.STATUS_LABELS[s]} for s in STATUSES]


def collections() -> list[dict[str, str]]:
    """`usage` 各集合的白話名稱 `[{name, label}]`（模組登記計數時給的名稱，畫面照登）。"""
    return [{"name": c.name, "label": c.label} for c in limits_counted.counted_collections()]


def get_company(db: Session, company_id: uuid.UUID) -> dict[str, Any]:
    """`GET /companies/{id}`：清單的欄位，加上訂閱、帳單、老闆的 email、集合名稱與繳費週期選項。"""
    filters, params = _filters(None, None, None, company_id)
    row = db.execute(text(_LIST.format(filters=filters)), {**params, "limit": 1}).first()
    if row is None:
        raise missing()
    [out] = _items(db, [row])
    sub = db.get(SubscriptionRow, company_id)
    out["subscription"] = (
        # 停權原因是營運人員自己寫的說明，只在平台後台顯示
        {**subscription.subscription_out(sub), "suspended_reason": sub.suspended_reason}
        if sub is not None
        else None
    )
    out["bills"] = platform_api.list_bills(db, company_id=company_id)
    out["owners"] = [{"email": e} for e in permissions.owner_emails(db, company_id)]
    out["collections"] = collections()
    # 改方案時可以選的繳費週期
    out["cycle_options"] = [{"value": c, "label": CYCLE_LABELS[c]} for c in CYCLES]
    # 延長試用可以填的天數範圍（畫面照登，與 `subscription.extend_trial` 的檢查同一個常數）
    out["extend_trial_days"] = {"min": 1, "max": subscription.TRIAL_EXTEND_MAX_DAYS}
    return out


def ensure_exists(db: Session, company_id: uuid.UUID) -> None:
    found = db.execute(
        text("SELECT 1 FROM workspace WHERE id = :c AND tax_id IS NOT NULL"), {"c": company_id}
    ).first()
    if found is None:
        raise missing()


def _locked(db: Session, company_id: uuid.UUID) -> SubscriptionRow:
    ensure_exists(db, company_id)
    row = subscription.lock(db, company_id)
    if row is None:
        raise subscription.no_subscription()
    return row


def change_plan(
    db: Session, company_id: uuid.UUID, body: dict[str, Any], operator_id: uuid.UUID, now: datetime
) -> dict[str, Any]:
    """`POST /companies/{id}/plan {plan_code, cycle, extra_seats}`：與公司端選擇方案的效果相同
    （試用、唯讀、停用中立即排入開帳單）。回傳平台稽核的 detail。"""
    ensure_exists(db, company_id)
    row = subscription.choose(
        db,
        company_id,
        body.get("plan_code"),
        body.get("cycle"),
        body.get("extra_seats", 0),
        now,
        operator_id=operator_id,
    )
    return {
        "plan_code": row.pending_plan_code,
        "cycle": row.pending_cycle,
        "extra_seats": row.pending_extra_seats,
        "status": row.status,
    }


def extend_trial(
    db: Session, company_id: uuid.UUID, body: dict[str, Any], now: datetime
) -> dict[str, Any]:
    row = _locked(db, company_id)
    before, after = subscription.extend_trial(row, body.get("days"), now)
    db.add(row)
    db.flush()
    assert row.trial_ends_at is not None
    return {
        "from": before,
        "to": after,
        "days": body.get("days"),
        "trial_ends_at": clock.iso(row.trial_ends_at),
    }


def suspend(
    db: Session, company_id: uuid.UUID, body: dict[str, Any], now: datetime
) -> dict[str, Any]:
    row = _locked(db, company_id)
    before, after = subscription.suspend(row, body.get("reason"), now)
    db.add(row)
    db.flush()
    # 停權原因是營運人員自己寫的說明，記在訂閱列與平台稽核
    return {"from": before, "to": after, "reason": row.suspended_reason}


def unsuspend(db: Session, company_id: uuid.UUID, now: datetime) -> dict[str, Any]:
    row = _locked(db, company_id)
    done = subscription.unsuspend(db, row, now)
    db.add(row)
    db.flush()
    return {
        "from": done.before,
        "to": done.after,
        "shifted_seconds": done.shifted_seconds,
        "applied_bills": done.applied_bills,
    }
