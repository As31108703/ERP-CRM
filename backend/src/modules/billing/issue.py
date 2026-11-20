"""開立訂閱費帳單：平台工作 `billing.issue_bill`（細部設計 §5.5.4，preflight R-21）。

**這是 `billing` 唯一 import 子專案 2 的檔案**（計畫裁定 23：平台後台只排入工作）。

payload `{company_id, operator_id | None, period_start}`；自動排入（選擇方案、每日排程的續期）的
`dedup_key = bill:{company_id}:{period_start}`（`subscription.enqueue_bill`）。

1. 讀訂閱：暫停或已刪除的公司、或排入後已不適用的期間（例如已經換期）不開，工作照樣完成。
   同一期已有未作廢的帳單時只補寄帳單信（寄過的不重寄）。
   公司已有另一期待付款的帳單時不開第二張（一家公司同時最多一張待付款帳單，I-1）。
2. 金額（`bills.quote`）：方案價（依週期）＋加購人數 × 加購單價，稅額 `add_tax` 5%。方案價格為 0
   時不建立任何單據，平台稽核記 `billing.plan_price_missing`（後台顯示），工作結束不重試（營運
   人員設定價格後以後台「開立帳單」重新排入）。
   不會因重試而改變的失敗（409／422：沒有設定營運公司、營運公司的客戶已封存、金額與出貨單不符、
   公司沒有統一編號、已有待付款帳單）一律結束工作並記平台稽核 `billing.issue_failed {code}`，
   不會重試到 `dead` 而永遠佔住去重鍵（M-3）。排程排入的工作，同一家公司、同一期、同一原因
   只記一次（M-4）。
3. 在營運公司（`app.billing.operator_company_id`；沒有設定時工作失敗 `operator_company_missing`）
   以系統身分執行命令 `billing.issue_operator_doc`（收據 key `bill:{bill_id}`）：
   - 訂單的買方快照是客戶公司的名稱與老闆的 email（B2B 發票不列印，以 email 寄送）；
   - 找營運公司的 crm 客戶（`_customer`，不比名稱）：先以客戶公司 id 推得的編號
     （`customer_code`：`WS` + 公司 id，建立時寫入，是權威鍵），再以統一編號（Task 9 建立、沒有
     這個編號的舊客戶）。統一編號曾被刪除的公司使用過（`workspace.tax_id_released_at`，重新註冊）
     時，統一編號對到的是舊公司的客戶：不沿用，把舊客戶的統一編號移除（交易單據保留當時的
     買方資料），為新公司建立新的客戶（修正回合 1 m-7）。找不到時建立（編號、名稱與發票抬頭
     是客戶公司的）；
   - 服務類商品 `PLAN-{plan}-{cycle}`、`SEAT-{cycle}` 不存在時建立（`item_type=service`、應稅）；
   - `sales.api.create_order(..., price_includes_tax=False, confirm=True)`，再以 `ship_order`
     過帳出貨：
     子專案 2 自然寫入 `sale` 發票請求，子專案 4 依一般流程開立 B2B 發票（不另外請求開票）。
     **V3 查證**若改成「收款時才開發票」，只要把這裡的 `ship_order` 移到收款時（`settlement.py`），
     帳單只記訂單；
   - 出貨單的未稅與稅額必須等於帳單的金額（例如營運公司有價格規則套用到這些商品時），不相等時
     整筆回滾；
   - 同一個交易寫入 `billing_bill`（`open`、`due_date = period_start`）與平台稽核
     `billing.bill_issued`。
   公司列鎖讓同時執行的兩筆工作依序進行，第二筆看到已有帳單就直接回傳。
4. 寄帳單信給客戶公司所有 owner（`mails.send`，種類 `bill_issued`，每張帳單一次），再交給收款
   轉接器（`collector.current().charge`；人工收款一律 pending）。

系統作廢的帳單（`bills.withdraw`：停止訂閱、恢復訂閱時過期的帳單，Task 10 修正回合 1 I-2）由
平台工作 `billing.reverse_operator_doc` 在營運公司以系統身分執行命令
`billing.reverse_operator_doc`（收據 key `reverse:{bill_id}`）沖回出貨單
（`sales.api.reverse_shipment`：還沒開發票時作廢出貨單與訂單、撤回發票請求；已開發票時開銷貨
退回單，子專案 4 依一般流程作廢發票或開折讓），平台稽核 `billing.operator_doc_reversed`
`{bill_id, result}`。發票正在開立時稍後重試；其他不會因重試而改變的失敗（409／422，例如期間
已鎖帳）結束工作並記平台稽核 `billing.operator_doc_reverse_failed {bill_id, code}`，由我們的
會計在營運公司處理。
"""

import uuid
from datetime import date
from typing import Any

from loguru import logger
from sqlalchemy import func, select, text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.billing import bills, collector, mails, plans, subscription
from src.modules.billing.entity import SubscriptionRow
from src.modules.erp.inventory import api as inventory_api
from src.modules.erp.inventory import items as inventory_items
from src.modules.erp.parties import api as parties_api
from src.modules.erp.parties import service as parties_service
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.shipment_entity import ShipmentLineRow
from src.platform import commands, jobs, permissions, platform_audit
from src.platform.commands import Command
from src.platform.context import CommandContext, WorkspaceRow

ISSUE_OPERATOR_DOC = "billing.issue_operator_doc"
REVERSE_OPERATOR_DOC = bills.REVERSE_OPERATOR_DOC
CUSTOMER_DETACHED = "billing.operator_customer_detached"

commands.register_production(
    subscription.MODULE,
    Command(
        ISSUE_OPERATOR_DOC,
        "sales:write",
        "system",
        label="開立訂閱費帳單",
        cloud_only=True,
        allow_system=True,
    ),
)


commands.register_production(
    subscription.MODULE,
    Command(
        REVERSE_OPERATOR_DOC,
        "sales:write",
        "system",
        label="沖回訂閱費帳單的出貨單",
        cloud_only=True,
        allow_system=True,
    ),
)


def operator_missing() -> Problem:
    return Problem(409, "operator_company_missing", "沒有設定營運公司，不能開立訂閱費帳單")


# --- 營運公司的單據 --------------------------------------------------------------------


def customer_code(company_id: uuid.UUID) -> str:
    """營運公司裡代表這家客戶公司的客戶編號（由公司 id 推得，不會與別家公司相同）。"""
    return f"WS{company_id.hex}"


_REREGISTERED = text(
    "SELECT 1 FROM workspace WHERE tax_id = :t AND id <> :c AND tax_id_released_at IS NOT NULL "
    "LIMIT 1"
)
_DETACH_TAX_ID = text(
    "UPDATE party_trade_profile SET tax_id = NULL, row_version = row_version + 1, "
    "updated_at = :now WHERE company_id = :op AND party_id = :p"
)


def _archived(company: WorkspaceRow) -> Problem:
    return Problem(
        409,
        "operator_customer_archived",
        f"營運公司裡統一編號 {company.tax_id} 的客戶已封存，請先取消封存再開立帳單",
    )


def _customer(ctx: CommandContext, company: WorkspaceRow) -> uuid.UUID:
    """營運公司裡這家客戶公司的 crm 客戶（見模組說明第 3 點），找不到時建立。"""
    assert company.tax_id is not None
    operator = ctx.require_workspace().id
    code = customer_code(company.id)
    matches = parties_api.match_parties(
        ctx.db, operator, "customers", codes=(code,), tax_ids=(company.tax_id,)
    )
    mine = next(iter(matches.by_code.values()), None)
    if mine is not None:
        if mine.archived:
            raise _archived(company)
        return mine.party_id
    found = matches.by_tax_id.get(company.tax_id)
    if found is not None:
        reregistered = (
            ctx.db.execute(_REREGISTERED, {"t": company.tax_id, "c": company.id}).first()
            is not None
        )
        if not reregistered:
            if found.archived:
                raise _archived(company)
            return found.party_id
        # 統一編號屬於重新註冊的新公司：舊公司的客戶不再帶這個統一編號
        ctx.db.execute(_DETACH_TAX_ID, {"now": ctx.now, "op": operator, "p": found.party_id})
        platform_audit.record(
            ctx.db,
            action=CUSTOMER_DETACHED,
            company_id=company.id,
            detail={"party_id": str(found.party_id)},
            at=ctx.now,
        )
    body = {
        "name": company.company_name,
        "profile": {
            "code": code,
            "tax_id": company.tax_id,
            "invoice_title": company.company_name,
        },
    }
    return uuid.UUID(parties_service.create_customer(ctx, body))


def _item(ctx: CommandContext, code: str, name: str) -> uuid.UUID:
    """服務類商品（以編號找，不存在時建立）。"""
    found = inventory_api.match_items(ctx, {code}, set()).get(code)
    if found is not None:
        return found.item_id
    body = {"code": code, "name": name, "item_type": "service", "tax_type": "taxable"}
    return uuid.UUID(inventory_items.create_item(ctx, body))


def _buyer(ctx: CommandContext, company: WorkspaceRow) -> dict[str, str | None]:
    """訂單的買方快照：名稱是客戶公司的名稱，email 是客戶公司的老闆（帳單聯絡人；B2B 電子發票
    不列印時以 email 寄送）。"""
    emails = permissions.owner_emails(ctx.db, company.id)
    return {"name": company.company_name, "email": emails[0] if emails else None}


def _shipment_amounts(ctx: CommandContext, shipment_id: uuid.UUID) -> tuple[int, int]:
    """已過帳出貨單的未稅與稅額（元，過帳時存下的金額）。"""
    net, tax = ctx.db.execute(
        select(
            func.coalesce(func.sum(ShipmentLineRow.net_amount), 0),
            func.coalesce(func.sum(ShipmentLineRow.tax_amount), 0),
        ).where(
            ShipmentLineRow.workspace_id == ctx.require_workspace().id,
            ShipmentLineRow.doc_id == shipment_id,
        )
    ).one()
    return int(net), int(tax)


def _issue_handler(
    q: bills.Quote, company: WorkspaceRow, bill_id: uuid.UUID, operator_id: uuid.UUID | None
) -> Any:
    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        existing = bills.current(ctx.db, q.company_id, q.period_start)
        if existing is not None:
            return str(existing.id)
        if bills.open_bill(ctx.db, q.company_id) is not None:
            raise Problem(409, "bill_open", subscription.BILL_OPEN_MESSAGE)
        operator = ctx.require_workspace().id
        customer_id = _customer(ctx, company)
        lines = [
            {
                "item_id": _item(ctx, line.code, line.label),
                "qty": str(line.qty),
                "unit_price_minor": line.unit_price * 100,
            }
            for line in q.lines
        ]
        doc_date = subscription.taipei_date(ctx.now)
        order_id = sales_api.create_order(
            ctx,
            customer_id=customer_id,
            doc_date=doc_date,
            lines=lines,
            price_includes_tax=False,
            confirm=True,
            buyer=_buyer(ctx, company),
        )
        # V3 查證前的預設：帳單開立時過帳（發票與帳單一起開立，細部設計 §5.5.4 第 3 點）
        shipment_id = sales_api.ship_order(ctx, order_id, doc_date)
        if _shipment_amounts(ctx, shipment_id) != (q.amount_net, q.tax):
            raise Problem(
                409,
                "bill_amount_mismatch",
                "營運公司出貨單的金額與帳單不同（可能套用了價格規則），請檢查營運公司的價格規則",
            )
        ctx.db.add(
            bills.new_bill(
                q,
                bill_id=bill_id,
                operator_company_id=operator,
                order_id=order_id,
                sales_doc_id=shipment_id,
                now=ctx.now,
            )
        )
        platform_audit.record(
            ctx.db,
            action=bills.BILL_ISSUED,
            company_id=q.company_id,
            operator_id=operator_id,
            detail={
                "bill_id": str(bill_id),
                "period_start": q.period_start.isoformat(),
                "total": q.total,
            },
            at=ctx.now,
        )
        ctx.db.flush()
        return str(bill_id)

    return handler


# --- 工作 ------------------------------------------------------------------------------


def _uuid(value: object) -> uuid.UUID | None:
    return uuid.UUID(str(value)) if value else None


def _send_mail(job: jobs.JobContext, bill_id: uuid.UUID) -> None:
    with Session(job.engine) as db:
        bill = db.get(bills.BillRow, bill_id)
        if bill is None or bill.status == bills.VOID:
            return
        plan = plans.get(db, bill.plan_code)
        company = db.get(WorkspaceRow, bill.company_id)
        subject, body = bills.mail_text(
            bill,
            plan.name if plan is not None else bill.plan_code,
            company.company_name if company is not None else "",
            job.settings,
        )
    mails.send(
        job.engine,
        job.settings,
        bill.company_id,
        kind=mails.BILL_ISSUED,
        period_key=str(bill.id),
        subject=subject,
        body=body,
        now=job.now,
    )


def _charge(job: jobs.JobContext, bill_id: uuid.UUID) -> None:
    """交給收款轉接器；回 `paid` 時與人工登記相同（`bills.pay`）。"""
    with Session(job.engine) as db:
        bill = bills.lock(db, bill_id)
        if bill is None or bill.status != bills.OPEN:
            return
        result = collector.current().charge(bill)
        if result.status == "paid":
            source = collector.current().name
            bills.pay(db, bill, payment_ref=result.ref, now=job.now, source=source)
        db.commit()


# 不會因重試而改變結果的失敗（設定或資料要先有人處理）：工作結束（`done`）並寫平台稽核，
# 不重試到 `dead`（dead 的工作永遠佔著 `bill:{公司}:{期間}` 去重鍵，續期就排不進來，Task 9 M-3）
DETERMINISTIC_STATUSES = (409, 422)


def _audit_failure(
    db: Session,
    action: str,
    company_id: uuid.UUID,
    period_start: date | None,
    detail: dict[str, Any],
    *,
    operator_id: uuid.UUID | None,
    now: Any,
) -> None:
    """寫一筆開立失敗的平台稽核。排程自動排入的工作同一家公司、同一期、同一種原因只記一次
    （每日續期重排時不會每天多一筆，M-4）；營運人員手動開立的每次都記。"""
    full = {**detail, "period_start": period_start.isoformat() if period_start else None}
    if operator_id is None and platform_audit.exists(
        db, action=action, company_id=company_id, detail=full
    ):
        return
    platform_audit.record(
        db, action=action, company_id=company_id, operator_id=operator_id, detail=full, at=now
    )


def handle(job: jobs.JobContext) -> None:
    payload = job.job.payload
    company_id = uuid.UUID(str(payload["company_id"]))
    operator_id = _uuid(payload.get("operator_id"))
    operator = job.settings.app.billing.operator_company_id
    now = job.now
    raw_start = payload.get("period_start")
    start: date | None = date.fromisoformat(str(raw_start)) if raw_start else None

    def fail(db: Session, code: str, **detail: Any) -> None:
        _audit_failure(
            db,
            bills.ISSUE_FAILED,
            company_id,
            start,
            {"code": code, **detail},
            operator_id=operator_id,
            now=now,
        )
        db.commit()

    with Session(job.engine) as db:
        if operator is None:
            fail(db, operator_missing().code)
            return
        row = db.get(SubscriptionRow, company_id)
        if row is None:
            return
        if start is None:
            start = subscription.next_bill_start(row, now)
        if start is None or not subscription.bill_matches(row, start, now):
            # 排入後狀態已變（例如已換期、被暫停）：這筆工作不再適用
            logger.info("訂閱費帳單工作不適用，略過（公司 {}）", company_id)
            return
        existing = bills.current(db, company_id, start)
        q: bills.Quote | None = None
        if existing is not None:
            bill_id = existing.id
        else:
            other = bills.open_bill(db, company_id)
            if other is not None:
                # 已有另一期待付款的帳單：不再開第二張（不重複開出電子發票，I-1）
                fail(db, "bill_open", bill_id=str(other.id))
                return
            q = bills.quote(db, row, start)
            if q is None:
                plan_code, cycle, _seats, _end = subscription.bill_terms(row, start)
                _audit_failure(
                    db,
                    bills.PLAN_PRICE_MISSING,
                    company_id,
                    start,
                    {"plan_code": plan_code, "cycle": cycle},
                    operator_id=operator_id,
                    now=now,
                )
                db.commit()
                return
            company = db.get(WorkspaceRow, company_id)
            if company is None or company.tax_id is None:
                fail(db, "company_tax_id_missing")
                return
            db.expunge(company)
    if q is not None:
        new_id = uuid.uuid4()
        try:
            result = job.run_system(
                company_id=operator,  # type: ignore[arg-type]
                action=ISSUE_OPERATOR_DOC,
                handler=_issue_handler(q, company, new_id, operator_id),
                payload={"company_id": str(company_id), "period_start": start.isoformat()},
                key=f"bill:{new_id}",
            )
        except Problem as exc:
            if exc.status not in DETERMINISTIC_STATUSES:
                raise
            with Session(job.engine) as db:
                fail(db, exc.code)
            return
        bill_id = uuid.UUID(str(result.result))
    _send_mail(job, bill_id)
    _charge(job, bill_id)


def _reverse_handler(bill_id: uuid.UUID) -> Any:
    def handler(ctx: CommandContext, _payload: dict[str, Any]) -> str:
        bill = bills.lock(ctx.db, bill_id)
        if bill is None or bill.status != bills.VOID or bill.operator_sales_doc_id is None:
            return "none"
        return sales_api.reverse_shipment(
            ctx,
            bill.operator_sales_doc_id,
            bill.voided_reason or "訂閱費帳單作廢",
            subscription.taipei_date(ctx.now),
        )

    return handler


def reverse_handle(job: jobs.JobContext) -> None:
    """平台工作 `billing.reverse_operator_doc`：見模組說明最後一段。"""
    bill_id = uuid.UUID(str(job.job.payload["bill_id"]))
    with Session(job.engine) as db:
        bill = db.get(bills.BillRow, bill_id)
        if bill is None or bill.status != bills.VOID or bill.operator_sales_doc_id is None:
            return
        company_id, operator = bill.company_id, bill.operator_company_id
    try:
        result = job.run_system(
            company_id=operator,
            action=REVERSE_OPERATOR_DOC,
            handler=_reverse_handler(bill_id),
            payload={"bill_id": str(bill_id)},
            key=f"reverse:{bill_id}",
        )
    except Problem as exc:
        # 發票正在開立：稍後重試（開好之後改開銷貨退回單）
        if exc.code == "invoice_in_progress" or exc.status not in DETERMINISTIC_STATUSES:
            raise
        with Session(job.engine) as db:
            platform_audit.record(
                db,
                action=bills.OPERATOR_DOC_REVERSE_FAILED,
                company_id=company_id,
                detail={"bill_id": str(bill_id), "code": exc.code},
                at=job.now,
            )
            db.commit()
        return
    with Session(job.engine) as db:
        platform_audit.record(
            db,
            action=bills.OPERATOR_DOC_REVERSED,
            company_id=company_id,
            detail={"bill_id": str(bill_id), "result": result.result},
            at=job.now,
        )
        db.commit()


def invoice_lookup(
    db: Session, operator_company_id: uuid.UUID, shipment_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str | None]:
    return sales_api.shipment_invoice_nos(db, operator_company_id, shipment_ids)


jobs.register_kind(subscription.ISSUE_BILL, handle)
jobs.register_kind(REVERSE_OPERATOR_DOC, reverse_handle)
bills.register_invoice_lookup(invoice_lookup)
