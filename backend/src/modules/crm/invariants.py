"""CRM 一致性檢查（B§2 validateWorld 的筆數上限與參照、validateIntegrity 的失單原因與報價）。"""

import uuid
from typing import Any

from sqlalchemy import event, func
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import Session, select

from src.core.money import check_int
from src.core.problem import Problem, ensure
from src.modules.crm.entity import CrmRecordRow, QuoteRow
from src.modules.crm.service import (
    DRAFT,
    ISSUED,
    QUOTE_STATUSES,
    all_records,
    list_quotes,
    quote_digest,
)
from src.platform.records import (
    LOST,
    PRODUCTION,
    check_record_limit,
    crm_record_missing,
    record_limit,
    session_mode,
    within_limit,
)


def check_record_limits(db: Session, workspace_id: str) -> None:
    """每個通用紀錄集合與報價各最多 500 筆（正式模式依 APP__RECORD_LIMIT，預設不限制），
    否則 422 record_limit。"""
    if record_limit(db) is None:
        return
    stmt = (
        select(func.count())
        .select_from(CrmRecordRow)
        .where(CrmRecordRow.workspace_id == uuid.UUID(workspace_id))
        .group_by(CrmRecordRow.collection)  # type: ignore[arg-type]
    )
    ensure(
        all(within_limit(db, n) for n in db.execute(stmt).scalars()),
        422,
        "record_limit",
        "紀錄超出上限",
    )
    check_record_limit(db, QuoteRow, workspace_id)


def check_references(db: Session, workspace_id: str) -> None:
    """contacts、deals、cases、tasks、milestones 的 customer_id／case_id，以及報價的 case_id，
    都必須指向同工作區對應集合的紀錄，否則 404 record_missing。客戶本身的參照不檢查（照 B§2）。

    正式模式沒有筆數上限，不載入整家公司的紀錄：只檢查這個 Session 建立或修改過的紀錄
    （flush 事件自動收集，見 `_collect_touched`），參照以主鍵 (workspace_id, id) 查詢。
    正式模式不提供刪除，也沒有報價，既有紀錄的參照只會因這次寫入的紀錄而改變。
    Session 沒有標記模式時視為未知，走下面的完整檢查。"""
    if session_mode(db) == PRODUCTION:
        _check_touched_references(db)
        return
    rows = all_records(db, workspace_id)
    customers = {r.id for r in rows if r.collection == "customers"}
    cases = {r.id for r in rows if r.collection == "cases"}
    for r in rows:
        if r.collection == "customers":
            continue
        if r.customer_id is not None and r.customer_id not in customers:
            raise crm_record_missing()
        if r.case_id is not None and r.case_id not in cases:
            raise crm_record_missing()
    for q in list_quotes(db, workspace_id):
        if q.case_id not in cases:
            raise crm_record_missing()


# 正式模式：這個 Session 寫入過的 crm 紀錄主鍵 `{(workspace_id, id)}`
TOUCHED_KEY = "crm_touched_records"


@event.listens_for(OrmSession, "before_flush")
def _collect_touched(session: OrmSession, _context: Any, _instances: Any) -> None:
    """每次 flush 前，把 Session 中新增或修改的 `CrmRecordRow` 記進 `session.info`。

    由 ORM 的工作單元機械收集，不依賴寫入路徑自行登記；任何以 ORM 寫入 crm 紀錄的路徑都會
    被涵蓋。只在正式模式收集，模擬模式不受影響。"""
    if session_mode(session) != PRODUCTION:
        return
    touched: set[tuple[uuid.UUID, uuid.UUID]] = session.info.setdefault(TOUCHED_KEY, set())
    for obj in (*session.new, *session.dirty):
        if isinstance(obj, CrmRecordRow):
            touched.add((obj.workspace_id, obj.id))


def _refers_to(db: Session, workspace_id: uuid.UUID, ref: uuid.UUID, collection: str) -> bool:
    target = db.get(CrmRecordRow, {"workspace_id": workspace_id, "id": ref})
    return target is not None and target.collection == collection


def _check_touched_references(db: Session) -> None:
    for workspace_id, record_id in sorted(db.info.get(TOUCHED_KEY, ())):
        row = db.get(CrmRecordRow, {"workspace_id": workspace_id, "id": record_id})
        if row is None or row.collection == "customers":
            continue
        if row.customer_id is not None and not _refers_to(
            db, workspace_id, row.customer_id, "customers"
        ):
            raise crm_record_missing()
        if row.case_id is not None and not _refers_to(db, workspace_id, row.case_id, "cases"):
            raise crm_record_missing()


def _lost_reason_ok(deal: CrmRecordRow) -> None:
    ensure(
        deal.lost_reason is not None and deal.lost_reason.strip() != "",
        422,
        "lost_reason_required",
        "請填失單原因",
    )


def check_deals(db: Session, workspace_id: str) -> None:
    """失單（status = lost）的商機必須有非空白的失單原因，否則 422 lost_reason_required。

    正式模式比照 `check_references`：只檢查這個 Session 建立或修改過的商機（以主鍵查詢），
    不載入整家公司的商機。"""
    if session_mode(db) == PRODUCTION:
        for key in sorted(db.info.get(TOUCHED_KEY, ())):
            row = db.get(CrmRecordRow, {"workspace_id": key[0], "id": key[1]})
            if row is not None and row.collection == "deals" and row.status == LOST:
                _lost_reason_ok(row)
        return
    stmt = select(CrmRecordRow).where(
        CrmRecordRow.workspace_id == uuid.UUID(workspace_id),
        CrmRecordRow.collection == "deals",
        CrmRecordRow.status == LOST,
    )
    for d in db.exec(stmt):
        _lost_reason_ok(d)


def _quote_invalid(message: str) -> Problem:
    return Problem(422, "quote_invalid", message)


def check_quotes(db: Session, workspace_id: str) -> None:
    """同一案件最多一張 issued 報價；金額為範圍內整數（number_invalid）；legal_confirmation 為
    false、狀態合法；非草稿報價的摘要必須與內容相符。後三項不成立時 422 quote_invalid。"""
    quotes = list_quotes(db, workspace_id)
    issued_cases = set()
    for q in quotes:
        if q.status == ISSUED:
            if q.case_id in issued_cases:
                raise _quote_invalid("同案件不能有兩份有效報價")
            issued_cases.add(q.case_id)
    for q in quotes:
        check_int(q.amount_minor)
        if q.legal_confirmation is not False or q.status not in QUOTE_STATUSES:
            raise _quote_invalid("報價不符")
        if q.status != DRAFT and q.digest != quote_digest(q):
            raise _quote_invalid("報價摘要不符")
