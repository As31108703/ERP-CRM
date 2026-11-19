"""每日的訂閱排程 `billing.tick`（台北 02:00，平台工作；細部設計 §5.5.2，preflight R-21）。

先為沒有訂閱列的公司（訂閱尚未啟用時建立的公司）補上訂閱，條件與 migration 的回填相同
（標準方案、年繳、付費中、本期一年），平台稽核 `billing.subscription_backfilled`；不會事後
變成試用。

對每一家有訂閱的公司（營運公司、暫停與已刪除的除外）；期限一律以台北的日曆日比較
（期限當天的排程就轉換）：

1. 狀態轉換（`subscription.advance`）：以系統身分執行命令 `billing.status_change`（公司列鎖內
   重新計算，與使用者的選擇方案依序執行），每一步寫一筆平台稽核 `billing.status_changed`
   （`detail = {"from", "to"}`；換期是 `billing.period_renewed`），公司的稽核紀錄另有一筆
   「方案狀態變更」。收據 key 帶日期：同一天重跑不會重複轉換。
2. 停用或試用到期滿 90 天（`purge_after`）：排入 Task 10 的平台工作 `billing.purge`
   （`dedup_key` 每家公司一次）。
3. 付費中與逾期（沒有申請停止訂閱）在本期結束前 7 天內：下一期還沒有帳單時排入 Task 9 的
   平台工作 `billing.issue_bill`（計畫裁定 22；`dedup_key = bill:{公司}:{下一期開始日}`）。
4. 提醒信（`mails.due` → `mails.send`，以 `billing_reminder_log` 去重）。

一家公司失敗只記下（不含資料內容）並繼續下一家；整個工作照樣完成，隔天再算。
沒有啟用訂閱（preflight R-6）時不做任何事。

`billing.purge`（Task 10）在這裡先登記成「稍後再試」的工作種類（6 小時後再試，不計次數），
讓排程能排入；Task 10 以同名 `jobs.register_kind` 取代並刪掉佔位。
"""

import uuid
from collections.abc import Callable
from datetime import datetime, time, timedelta
from typing import Any

from loguru import logger
from sqlmodel import Session, col, select

from src.core.problem import Problem
from src.modules.billing import bills, mails, subscription
from src.modules.billing.entity import (
    CANCELLED,
    CLOSED,
    READ_ONLY,
    SUSPENDED,
    SubscriptionRow,
)
from src.platform import jobs, platform_audit
from src.platform.context import CommandContext, WorkspaceRow

TICK_KIND = "billing.tick"
TICK_AT = time(2, 0)
PURGE = "billing.purge"
STATUS_CHANGED = "billing.status_changed"
PERIOD_RENEWED = "billing.period_renewed"
BACKFILLED = "billing.subscription_backfilled"
# 還沒有實作的工作（Task 10）稍後再試的間隔
PENDING_DEFER = timedelta(hours=6)
# 下一期的帳單在本期結束前幾天開立（計畫裁定 22）
BILL_LEAD_DAYS = 7


class _Unchanged(Problem):
    """鎖內重新計算時已經沒有可做的轉換（例如同時有人選了方案）：整筆回滾、不留紀錄。"""

    def __init__(self) -> None:
        super().__init__(409, "subscription_unchanged", "訂閱狀態沒有變化")


def _candidates(db: Session, operator: uuid.UUID | None) -> list[uuid.UUID]:
    stmt = select(SubscriptionRow.company_id).where(
        col(SubscriptionRow.status).not_in([SUSPENDED, CLOSED])
    )
    if operator is not None:
        stmt = stmt.where(col(SubscriptionRow.company_id) != operator)
    return list(db.exec(stmt.order_by(col(SubscriptionRow.company_id))).all())


def _would_change(db: Session, company_id: uuid.UUID, now: datetime) -> bool:
    """不加鎖預先判斷（只在記憶體中轉換，不提交）。"""
    row = db.get(SubscriptionRow, company_id, populate_existing=True)
    if row is None:
        return False
    changed = subscription.step(db, row, now) is not None
    db.expunge(row)
    return changed


def _status_change(now: datetime) -> Callable[[CommandContext, dict[str, Any]], str]:
    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        company_id = ctx.require_workspace().id
        row = subscription.lock(ctx.db, company_id)
        if row is None:
            raise _Unchanged()
        moves = subscription.advance(ctx.db, row, now)
        if not moves:
            raise _Unchanged()
        ctx.db.add(row)
        ctx.db.flush()
        for before, after in moves:
            if after == subscription.RENEWED:
                platform_audit.record(
                    ctx.db,
                    action=PERIOD_RENEWED,
                    company_id=company_id,
                    detail={"plan_code": row.plan_code, "cycle": row.cycle},
                    at=ctx.now,
                )
            else:
                platform_audit.record(
                    ctx.db,
                    action=STATUS_CHANGED,
                    company_id=company_id,
                    detail={"from": before, "to": after},
                    at=ctx.now,
                )
        return str(company_id)

    return handler


def _transition(job: jobs.JobContext, company_id: uuid.UUID, now: datetime) -> None:
    day = now.astimezone(jobs.TAIPEI).date().isoformat()
    try:
        job.run_system(
            company_id=company_id,
            action=subscription.STATUS_CHANGE,
            handler=_status_change(now),
            payload={"date": day},
            key=f"{TICK_KIND}:{company_id}:{day}",
        )
    except _Unchanged:
        return


def _purge_due(db: Session, row: SubscriptionRow, now: datetime) -> None:
    if row.status not in (READ_ONLY, CANCELLED) or not subscription.reached(row.purge_after, now):
        return
    jobs.insert_job(
        db,
        PURGE,
        {"company_id": str(row.company_id)},
        company_id=None,
        dedup_key=f"{PURGE}:{row.company_id}",
        now=now,
    )


def _bill_due(db: Session, row: SubscriptionRow, now: datetime) -> None:
    """本期結束前 7 天內、下一期還沒有帳單時排入開帳單（停止訂閱的不開）。"""
    end = row.current_period_end
    if (
        row.status not in subscription.RENEWING_STATUSES
        or row.cancel_requested_at is not None
        or end is None
        or subscription.days_until(end, now) > BILL_LEAD_DAYS
    ):
        return
    start = subscription.taipei_date(end)
    if bills.current(db, row.company_id, start) is None:
        subscription.enqueue_bill(db, row.company_id, start, now)


def _company_name(db: Session, company_id: uuid.UUID) -> str:
    company = db.get(WorkspaceRow, company_id)
    return company.company_name if company is not None else ""


def _after(job: jobs.JobContext, company_id: uuid.UUID, now: datetime) -> None:
    """轉換之後：到期的刪除與下一期的帳單排入工作，該寄的提醒信寄出。"""
    with Session(job.engine) as db:
        row = db.get(SubscriptionRow, company_id)
        if row is None:
            return
        _purge_due(db, row, now)
        _bill_due(db, row, now)
        db.commit()
        reminders = mails.due(row, _company_name(db, company_id), now)
    for reminder in reminders:
        mails.send(
            job.engine,
            job.settings,
            company_id,
            kind=reminder.kind,
            period_key=reminder.period_key,
            subject=reminder.subject,
            body=reminder.body,
            now=now,
        )


def run(job: jobs.JobContext, now: datetime) -> int:
    """以 `now` 計算所有公司；回傳有狀態轉換的公司數。"""
    settings = job.settings
    if not subscription.billing_active(settings):
        return 0
    with Session(job.engine) as db:
        added = subscription.backfill_missing(db, now)
        for company_id in added:
            platform_audit.record(
                db,
                action=BACKFILLED,
                company_id=company_id,
                detail={"plan_code": subscription.BACKFILL_PLAN, "cycle": "yearly"},
                at=now,
            )
        db.commit()
        companies = _candidates(db, settings.app.billing.operator_company_id)
    changed = 0
    for company_id in companies:
        try:
            with Session(job.engine) as db:
                pending = _would_change(db, company_id, now)
            if pending:
                _transition(job, company_id, now)
                changed += 1
            _after(job, company_id, now)
        except Exception as exc:
            # 只記公司 id 與例外類型（不記內容），隔天再算
            logger.warning("訂閱排程處理公司 {} 失敗：{}", company_id, type(exc).__name__)
    return changed


def handle(job: jobs.JobContext) -> None:
    run(job, job.now)


def _not_yet(_job: jobs.JobContext) -> None:
    """Task 10 還沒有實作時，工作留在佇列稍後再試（不計次數、不會變成 dead）。"""
    raise jobs.Deferred(PENDING_DEFER)


jobs.register_kind(TICK_KIND, handle)
jobs.schedule(TICK_KIND, daily_at=TICK_AT)
# 先佔位：實作的 Task 已登記（先匯入）時不取代；之後才匯入的實作以同名登記取代這裡。
# Task 10 完成後刪掉這兩行
if PURGE not in jobs.registered_kinds():
    jobs.register_kind(PURGE, _not_yet)
