"""收款沖銷：事件讀取方 `billing.settlement_watch` 與平台工作 `billing.mark_paid`
（細部設計 §5.5.4「收款」，preflight R-21、R-22）。

我們的會計在營運公司以子專案 3 收款沖帳（銀行對帳單匯入或手動沖帳）。讀取方只看營運公司的
`arap.open_item_settled`／`arap.open_item_reopened`／`arap.open_item_reversed`，事件的 `doc_id` 對到
某張帳單的 `operator_sales_doc_id`（營運公司的出貨單）時，排入平台工作 `billing.mark_paid`
（`dedup_key = paid:{event.id}`）。讀取方本身不寫別家公司：`events.run_system` 固定是事件所屬的
公司（營運公司），客戶公司的寫入在平台工作裡以 `JobContext.run_system` 執行（R-21）。

- 已沖銷（settled）：以系統身分在**客戶公司**執行命令 `billing.mark_paid`（收據 key
  `paid:{event.id}`；唯讀時也可以執行）：帳單改為 `paid`，`subscription.apply_paid` 恢復訂閱
  （R-22，與平台後台的人工登記共用 `bills.pay`），發票號碼的快取順手更新。
- 取消沖帳（reopened）或出貨單沖回（reversed，例如營運公司作廢出貨單）：帳單改回 `open`；
  訂閱不在這裡改，由下一次 `billing.tick` 依 Task 8 的規則判斷。

事件依 `event.id` 處理：帳單記下最後處理的事件（`settlement_event_id`），兩筆工作不依順序
執行時，較舊的事件不會蓋掉較新的結果。沒有啟用訂閱（preflight R-6）時讀取方不做任何事。

客戶公司已刪除（Task 10，訂閱 `closed`）時，已沖銷的帳單直接在平台表登記已付（不進入那家公司），
工作照常完成，不會重試到 dead。
"""

import uuid
from typing import Any

from sqlmodel import Session

from src.config.settings import Settings
from src.core import clock
from src.modules.billing import bills, subscription
from src.modules.billing.entity import CLOSED, SubscriptionRow
from src.platform import commands, events, jobs
from src.platform.commands import Command
from src.platform.context import CommandContext, WorkspaceRow
from src.platform.events import BusinessEventRow

CONSUMER = "billing.settlement_watch"
MARK_PAID = "billing.mark_paid"
SETTLED = "arap.open_item_settled"
REOPENED = "arap.open_item_reopened"
REVERSED = "arap.open_item_reversed"
EVENT_TYPES = frozenset({SETTLED, REOPENED, REVERSED})

commands.register_production(
    subscription.MODULE,
    Command(
        MARK_PAID,
        subscription.MANAGE,
        "system",
        label="登記訂閱費收款",
        cloud_only=True,
        allow_system=True,
        allowed_when_read_only=True,
    ),
)


def watch(db: Session, event: BusinessEventRow, settings: Settings | None) -> None:
    """讀取方：營運公司的沖帳事件對到帳單時排入 `billing.mark_paid`。"""
    if settings is None or not subscription.billing_active(settings):
        return
    if event.company_id != settings.app.billing.operator_company_id or event.doc_id is None:
        return
    bill = bills.by_sales_doc(db, event.company_id, event.doc_id)
    if bill is None:
        return
    jobs.insert_job(
        db,
        MARK_PAID,
        {"bill_id": str(bill.id), "event_id": event.id, "event_type": event.event_type},
        company_id=None,
        dedup_key=f"paid:{event.id}",
        now=clock.utcnow(),
    )


def _mark_paid(bill_id: uuid.UUID, event_id: int) -> Any:
    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        bill = bills.lock(ctx.db, bill_id)
        if bill is None:
            return str(bill_id)
        bills.refresh_invoice_no(ctx.db, bill)
        bills.pay(
            ctx.db,
            bill,
            payment_ref=f"沖帳事件 {event_id}",
            now=ctx.now,
            source="settlement",
            event_id=event_id,
        )
        ctx.db.add(bill)
        ctx.db.flush()
        return str(bill_id)

    return handler


def _closed(db: Session, company_id: uuid.UUID) -> bool:
    """公司已刪除（訂閱 `closed` 或公司已封存）。"""
    row = db.get(SubscriptionRow, company_id)
    company = db.get(WorkspaceRow, company_id)
    return (row is not None and row.status == CLOSED) or (
        company is None or company.archived_at is not None
    )


def handle(job: jobs.JobContext) -> None:
    payload = job.job.payload
    bill_id = uuid.UUID(str(payload["bill_id"]))
    event_id = int(payload["event_id"])
    with Session(job.engine) as db:
        bill = db.get(bills.BillRow, bill_id)
        if bill is None:
            return
        company_id = bill.company_id
        if payload.get("event_type") == SETTLED and _closed(db, company_id):
            # 已刪除的公司（Task 10）：不能再以系統身分進入那家公司（404 company_missing，
            # 重試到 dead）。帳單是我們自己的帳務紀錄，直接在平台表登記已付（訂閱已關閉，
            # `apply_paid` 不會改它），工作照常完成
            locked = bills.lock(db, bill_id)
            assert locked is not None
            bills.refresh_invoice_no(db, locked)
            bills.pay(
                db,
                locked,
                payment_ref=f"沖帳事件 {event_id}",
                now=job.now,
                source="settlement",
                event_id=event_id,
            )
            db.commit()
            return
        if payload.get("event_type") != SETTLED:
            locked = bills.lock(db, bill_id)
            assert locked is not None
            bills.refresh_invoice_no(db, locked)
            bills.reopen(db, locked, event_id=event_id, now=job.now)
            db.commit()
            return
    job.run_system(
        company_id=company_id,
        action=MARK_PAID,
        handler=_mark_paid(bill_id, event_id),
        payload={"bill_id": str(bill_id), "event_id": event_id},
        key=f"paid:{event_id}",
    )


events.register_consumer(CONSUMER, watch, event_types=EVENT_TYPES, with_settings=True)
jobs.register_kind(MARK_PAID, handle)
