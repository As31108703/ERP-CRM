"""電子發票的 HTTP（只在正式模式掛上；讀取 `einvoice:read`，需要啟用 einvoice 模組）。

- `GET /api/v1/einvoice/requests/{request_id}/status` → `InvoiceStatusView | null`
- `GET /api/v1/einvoice/by-source?source_kind=&source_id=` → `{items: [InvoiceStatusView]}`

`InvoiceStatusView` 的形狀：`{invoice_id, number, status, status_label, issued_on}`。

作廢、註銷重開與折讓（Task 5；`einvoice:void`，`If-Match-Record` 是發票或折讓的 `row_version`，
回 `{result: id}`）：
- `POST /api/v1/einvoice/invoices/{id}/void {reason, buyer_contacted?}`（`einvoice.void`）：原因空白
  422 `reason_required`；來自出貨單的發票 409 `invoice_void_use_return`（要退貨請開銷貨退回單）；
  訂金已扣抵到出貨發票的訂金發票 409 `invoice_void_deposit_applied`（裁定 R-30）；
  `adjust.can_void` 不行 409 `void_not_allowed`，`detail = {reason, alternative: {kind:
  "allowance", label: "改開全額折讓單"}}`；B2B 沒有 `buyer_contacted: true` 422 `payload_invalid`。
- `POST …/invoices/{id}/cancel-reissue {reason, buyer_contacted?, corrections: {buyer_tax_id?,
  buyer_name?, buyer_email?, buyer_address?, carrier_type?, carrier_id?, npoban?}}`
  （`einvoice.cancel_reissue`）：規則同作廢（`can_void`；B2B 同樣要 `buyer_contacted: true`）。
- `POST …/invoices/{id}/allowances {reason, lines: [{description, qty, unit_price_minor,
  tax_type}]}`（`einvoice.allowance.create`，`source_kind = "manual"`）：超過剩餘可折讓額 422
  `allowance_exceeds`。
- `POST /api/v1/einvoice/allowances/{id}/void {reason}`（`einvoice.allowance.void`）：折讓不是
  已開立 409 `allowance_void_not_allowed`。
"""

import re
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Request

from src.core.problem import Problem, ensure
from src.modules.einvoice import adjust, allowances, api, issuing, voiding
from src.modules.einvoice.entity import EinvoiceAllowanceRow, EinvoiceRow
from src.platform import audit, commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import (
    CommandPipeline,
    MutationResponse,
    company_read,
    get_pipeline,
    raw_body,
)
from src.platform.records import RECORD_VERSION_HEADER, parse_record_version

MODULE = "einvoice"
READ = "einvoice:read"
VOID = "einvoice:void"
REASON_MAX = 200
MSG_USE_RETURN = (
    "這張發票來自出貨單 {doc_no}。要退貨請在出貨單開銷貨退回單；內容填錯請用『註銷重開』"
)
MSG_DEPOSIT_APPLIED = "這張訂金發票已經扣抵到出貨發票，不能作廢；請改開折讓單"
MSG_B2B_CONTACT = "作廢 B2B 發票前，請先聯絡買方取回或確認作廢"
MSG_ALLOWANCE_VOID = "這張折讓單目前不是已開立的狀態，不能作廢"
ALTERNATIVE = {"kind": "allowance", "label": "改開全額折讓單"}

commands.register_production(
    MODULE,
    Command("einvoice.void", VOID, "transition", label="作廢發票", allowed_when_read_only=True),
    Command("einvoice.cancel_reissue", VOID, "transition", label="註銷重開發票"),
    Command("einvoice.allowance.create", VOID, "create", label="開立折讓單"),
    Command(
        "einvoice.allowance.void",
        VOID,
        "transition",
        label="作廢折讓單",
        allowed_when_read_only=True,
    ),
)
_REQUEST_ID_RE = re.compile(r"[0-9]{1,18}", re.ASCII)
_SOURCE_KIND_MAX = 40

router = APIRouter(prefix="/api/v1/einvoice", dependencies=[Depends(commands.available(MODULE))])


def _query_invalid() -> Problem:
    return Problem(422, "query_invalid", "查詢條件不正確")


def _company(ctx: CommandContext) -> uuid.UUID:
    company = ctx.require_workspace()
    ensure(MODULE in company.modules, 403, "module_disabled", "模組未啟用")
    return company.id


def view_out(view: api.InvoiceStatusView) -> dict[str, Any]:
    return {
        "invoice_id": str(view.invoice_id) if view.invoice_id is not None else None,
        "number": view.number,
        "status": view.status,
        "status_label": view.status_label,
        "issued_on": view.issued_on.isoformat() if view.issued_on is not None else None,
    }


@router.get("/requests/{request_id}/status")
def request_status(
    request_id: str, ctx: CommandContext = Depends(company_read(READ))
) -> dict[str, Any] | None:
    company_id = _company(ctx)
    if _REQUEST_ID_RE.fullmatch(request_id) is None:
        raise _query_invalid()
    view = api.status_for(ctx.db, company_id, int(request_id))
    return view_out(view) if view is not None else None


@router.get("/by-source")
def by_source(
    source_kind: str | None = None,
    source_id: str | None = None,
    ctx: CommandContext = Depends(company_read(READ)),
) -> dict[str, Any]:
    company_id = _company(ctx)
    if not source_kind or len(source_kind) > _SOURCE_KIND_MAX or not source_id:
        raise _query_invalid()
    try:
        source = uuid.UUID(source_id)
    except ValueError:
        raise _query_invalid() from None
    views = api.by_source(ctx.db, company_id, source_kind, source)
    return {"items": [view_out(v) for v in views]}


# --- 作廢、註銷重開與折讓（Task 5）---------------------------------------------------------


def _invalid(message: str) -> Problem:
    return Problem(422, "payload_invalid", message)


def _reason(body: dict[str, Any]) -> str:
    value = body.get("reason")
    reason = value.strip() if isinstance(value, str) else ""
    if not reason or len(reason) > REASON_MAX:
        raise Problem(422, "reason_required", f"請填寫原因（{REASON_MAX} 字以內）")
    return reason


def _only(body: dict[str, Any], keys: set[str]) -> None:
    if not set(body) <= keys:
        raise _invalid("欄位不正確")


def _uuid(rid: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(rid)
    except ValueError:
        raise Problem(404, "record_missing", f"找不到這張{what}") from None


def _stale(current: int, version: int | None) -> None:
    if version is not None and current != version:
        raise Problem(
            409,
            "record_stale",
            "這筆資料剛被別人修改，請重新整理後再改",
            detail={"current_version": current},
        )


def _invoice(ctx: CommandContext, rid: str, version: int | None) -> EinvoiceRow:
    _company(ctx)
    inv = issuing.lock_invoice(ctx, _uuid(rid, "發票"))
    if inv is None:
        raise Problem(404, "record_missing", "找不到這張發票")
    _stale(inv.row_version, version)
    return inv


def _require_voidable(ctx: CommandContext, inv: EinvoiceRow) -> None:
    check = adjust.can_void(ctx.db, inv, ctx.now)
    if not check.allowed:
        raise Problem(
            409,
            "void_not_allowed",
            check.reason or adjust.MSG_NOT_ISSUED,
            detail={"reason": check.reason, "alternative": ALTERNATIVE},
        )


def void_invoice(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    _only(body, {"reason", "buyer_contacted"})
    reason = _reason(body)
    inv = _invoice(ctx, rid, version)
    if inv.request_kind == "sale":
        raise Problem(
            409, "invoice_void_use_return", MSG_USE_RETURN.format(doc_no=inv.source_doc_no or "")
        )
    if inv.request_kind == "deposit" and inv.request_id is not None:
        from src.modules.erp.sales import api as sales_api

        if sales_api.deposit_applied_total(ctx.db, inv.company_id, inv.request_id) > 0:
            raise Problem(409, "invoice_void_deposit_applied", MSG_DEPOSIT_APPLIED)
    _require_voidable(ctx, inv)
    if inv.kind == "b2b" and body.get("buyer_contacted") is not True:
        raise _invalid(MSG_B2B_CONTACT)
    voiding.request(ctx, inv, kind="void", reason=reason, note=True)
    return str(inv.id)


def cancel_reissue(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    _only(body, {"reason", "corrections", "buyer_contacted"})
    reason = _reason(body)
    inv = _invoice(ctx, rid, version)
    _require_voidable(ctx, inv)
    if inv.kind == "b2b" and body.get("buyer_contacted") is not True:
        # 註銷（或加值中心不支援時改送的作廢）同樣要先聯絡買方（規格 §5.6、§10 F8）
        raise _invalid(MSG_B2B_CONTACT)
    corrections = voiding.validate_corrections(ctx, inv, body.get("corrections"))
    voiding.request(ctx, inv, kind="cancel", reason=reason, corrections=corrections, note=True)
    return str(inv.id)


def create_allowance(
    ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None
) -> str:
    _only(body, {"reason", "lines"})
    reason = _reason(body)
    inv = _invoice(ctx, rid, version)
    lines = allowances.manual_lines(inv, body.get("lines"))
    allowance_id = allowances.create_allowance(
        ctx,
        inv,
        source_kind="manual",
        source_id=None,
        request_id=None,
        lines=lines,
        amount=sum(line.amount for line in lines),
        tax_amount=sum(line.tax for line in lines),
        reason=reason,
    )
    audit.note(
        ctx,
        target_kind="einvoice_allowance",
        target_id=str(allowance_id),
        changes={"invoice_id": str(inv.id), "reason": reason},
    )
    return str(allowance_id)


def void_allowance(ctx: CommandContext, body: dict[str, Any], rid: str, version: int | None) -> str:
    _only(body, {"reason"})
    reason = _reason(body)
    company_id = _company(ctx)
    allowance_id = _uuid(rid, "折讓單")
    row = ctx.db.get(EinvoiceAllowanceRow, allowance_id)
    if row is None or row.company_id != company_id:
        raise Problem(404, "record_missing", "找不到這張折讓單")
    issuing.lock_invoice(ctx, row.invoice_id)  # 先鎖發票、再鎖折讓（與背景工作同一個順序）
    locked = allowances.lock_allowance(ctx, allowance_id)
    assert locked is not None
    _stale(locked.row_version, version)
    if locked.status not in allowances.ISSUED_STATUSES:
        raise Problem(409, "allowance_void_not_allowed", MSG_ALLOWANCE_VOID)
    allowances.request_void(ctx, locked, reason)
    return str(locked.id)


CommandFn = Callable[[CommandContext, dict[str, Any], str, int | None], str]


def _add(path: str, action: str, fn: CommandFn) -> None:
    def endpoint(
        rid: str,
        request: Request,
        raw: bytes = Depends(raw_body),
        pipeline: CommandPipeline = Depends(get_pipeline),
    ) -> MutationResponse:
        header = request.headers.get(RECORD_VERSION_HEADER)

        def handler(ctx: CommandContext, body: dict[str, Any]) -> str:
            return fn(ctx, body, rid, parse_record_version(header))

        return pipeline.mutate(request, raw, action=action, handler=handler, module=MODULE)

    router.add_api_route(path, endpoint, methods=["POST"], name=action)


_add("/invoices/{rid}/void", "einvoice.void", void_invoice)
_add("/invoices/{rid}/cancel-reissue", "einvoice.cancel_reissue", cancel_reissue)
_add("/invoices/{rid}/allowances", "einvoice.allowance.create", create_allowance)
_add("/allowances/{rid}/void", "einvoice.allowance.void", void_allowance)
