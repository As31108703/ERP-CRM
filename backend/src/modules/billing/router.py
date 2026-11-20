"""「方案與帳單」的 HTTP（細部設計 §5.5.5），只在雲端正式模式掛上（自架版 404）。

- `GET /api/v1/billing`（`billing:manage`，只有 owner）
  → `{subscription, plan, plans, usage, seats}`：
  - `subscription`：目前的訂閱（`subscription_out`），另帶 `can_cancel`、`can_resume` 與
    `until: {label, value} | null`（`cancel.flags`：可以停止、恢復訂閱與畫面上的到期日，前端照用）；
    沒有訂閱資料（訂閱未啟用）時 null；
  - `plan`：目前的方案；`plans`：可以選擇的方案（有效、不含試用，依 `sort`）；
  - `usage`：各集合的筆數與上限 `[{collection, label, count, limit}]`；`seats`：`{used, limit}`；
  - `cycles`：可以選的繳費週期 `[{value, label}]`；`cancel_explain`：停止訂閱前的說明（Task 13 的
    停止訂閱對話框照登，90 天唯讀與資料處理）。
- `POST /api/v1/billing/choose-plan {plan_code, cycle, extra_seats}`（命令 `billing.choose_plan`，
  唯讀時也可以執行）。
- `POST /api/v1/billing/cancel {confirm_downloaded}`（命令 `billing.cancel`，Task 10）：停止訂閱；
  沒有勾選「我已下載並保存完整資料」422 `download_confirm_required`。
- `POST /api/v1/billing/resume {}`（命令 `billing.resume`，Task 10）：取消停止訂閱的申請，或停用中
  重新訂閱（排入新帳單）。
- `GET /api/v1/billing/bills`（`billing:manage`）→ 本公司的帳單
  `[{id, period_start, period_end, plan_name, total, status, status_label, due_date, einvoice_no,
  paid_at}]`，
  依期間由新到舊；發票號碼以營運公司出貨單為準（Task 9）。
- `GET /api/v1/billing/bills/{id}/invoice.pdf`（`billing:manage`）：營運公司開給本公司的 B2B
  電子發票證明聯（子專案 4 的 `einvoice.api.b2b_proof`）。別家公司的帳單一律 404 `bill_missing`；
  發票還沒開立 409 `invoice_status`。
"""

from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from src.core import clock
from src.core.problem import Problem, ensure
from src.modules.billing import bills, cancel, plans, subscription
from src.modules.billing.entity import CYCLE_LABELS, CYCLES, SubscriptionRow
from src.modules.einvoice import api as einvoice_api
from src.modules.einvoice import pdf as einvoice_pdf
from src.platform import limits, limits_counted
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)

router = APIRouter(prefix="/api/v1/billing")


CANCEL_EXPLAIN = (
    "停止訂閱後，本期（試用期）結束時公司轉為唯讀；帳單逾期或已經唯讀時立即轉為唯讀。"
    "唯讀期間只能查詢與匯出，不能新增或修改資料。"
    f"唯讀 {subscription.CANCELLED_READ_ONLY_DAYS} 天後，公司的所有資料會永久刪除，無法復原。"
    "電子發票與帳簿依法須保存的資料，請在刪除前下載完整資料匯出包自行保存。"
    "刪除前都可以恢復訂閱。"
)


def usage_out(ctx: CommandContext, record_limit: int | None) -> list[dict[str, Any]]:
    company_id = ctx.require_workspace().id
    return [
        {
            "collection": c.name,
            "label": c.label,
            "count": c.count(ctx.db, company_id),
            "limit": record_limit,
        }
        for c in limits_counted.counted_collections()
    ]


def seats_out(ctx: CommandContext, found: limits.Limits) -> dict[str, int | None]:
    return {"used": limits.seats_used(ctx.db, ctx.require_workspace().id), "limit": found.seats}


@router.get("")
def read_billing(
    ctx: CommandContext = Depends(company_read(subscription.MANAGE)),
) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    found = limits.for_company(ctx)
    row = ctx.db.get(SubscriptionRow, company_id)
    plan = plans.get(ctx.db, row.plan_code) if row is not None else None
    return {
        "subscription": (
            {**subscription.subscription_out(row), **cancel.flags(row)} if row is not None else None
        ),
        "plan": plans.plan_out(plan) if plan is not None else None,
        "plans": [plans.plan_out(p) for p in plans.choosable(ctx.db)],
        "usage": usage_out(ctx, found.record_limit),
        "seats": seats_out(ctx, found),
        "cycles": [{"value": c, "label": CYCLE_LABELS[c]} for c in CYCLES],
        "cancel_explain": CANCEL_EXPLAIN,
    }


@router.post("/choose-plan")
def choose_plan(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        ensure(
            set(body) == {"plan_code", "cycle", "extra_seats"}, 422, "payload_invalid", "參數不符"
        )
        return subscription.choose_plan(ctx, body["plan_code"], body["cycle"], body["extra_seats"])

    return pipeline.mutate(
        request, raw, action=subscription.CHOOSE_PLAN, handler=handler, module=None
    )


@router.post("/cancel")
def cancel_subscription(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        ensure(set(body) <= {"confirm_downloaded"}, 422, "payload_invalid", "參數不符")
        return cancel.cancel(ctx, confirm_downloaded=body.get("confirm_downloaded"))

    return pipeline.mutate(request, raw, action=subscription.CANCEL, handler=handler, module=None)


@router.post("/resume")
def resume_subscription(
    request: Request,
    raw: bytes = Depends(raw_body),
    pipeline: CommandPipeline = Depends(get_pipeline),
) -> MutationResponse:
    def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
        ensure(not body, 422, "payload_invalid", "參數不符")
        return cancel.resume(ctx)

    return pipeline.mutate(request, raw, action=subscription.RESUME, handler=handler, module=None)


@router.get("/bills")
def list_bills(
    ctx: CommandContext = Depends(company_read(subscription.MANAGE)),
) -> list[dict[str, Any]]:
    rows = bills.of_company(ctx.db, ctx.require_workspace().id)
    names = bills.plan_names(ctx.db, rows)
    numbers = bills.invoice_nos(ctx.db, rows)
    return [
        {
            "id": str(r.id),
            "period_start": r.period_start.isoformat(),
            "period_end": r.period_end.isoformat(),
            "plan_name": names.get(r.plan_code),
            "total": r.total,
            "status": r.status,
            "status_label": bills.STATUS_LABELS.get(r.status, r.status),
            "due_date": r.due_date.isoformat(),
            "einvoice_no": numbers.get(r.id),
            "paid_at": clock.iso(r.paid_at) if r.paid_at is not None else None,
        }
        for r in rows
    ]


INVOICE_NOT_READY = "這張帳單的電子發票還沒有開立，開立後就可以下載"


@router.get("/bills/{bill_id}/invoice.pdf")
def bill_invoice(
    bill_id: str, ctx: CommandContext = Depends(company_read(subscription.MANAGE))
) -> Response:
    row = ctx.db.get(bills.BillRow, bills.parse_id(bill_id))
    if row is None or row.company_id != ctx.require_workspace().id:
        raise bills.missing()
    found = None
    if row.operator_sales_doc_id is not None:
        found = einvoice_api.b2b_proof(
            ctx.db,
            ctx.settings,
            row.operator_company_id,
            source_kind="shipment",
            source_id=row.operator_sales_doc_id,
        )
    if found is None:
        raise Problem(409, "invoice_status", INVOICE_NOT_READY)
    number, content = found
    return Response(
        content,
        media_type=einvoice_pdf.MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{number}-proof.pdf"'},
    )
