"""子專案 2 `adjustment` 請求（銷貨退回、純折讓）的處理（細部設計 §5.9 第 1 點；Task 5）。

- `process(ctx, request) -> bool`：在子專案 2 過帳的同一個交易（`accept`）或原發票開立的交易
  （`process_waiting`）內執行，**不拋錯**（資料問題建立 `rejected` 的折讓等人處理，裁定 R-31）。
  1. 原開立請求（`original_request_id`）的發票（最新一張，不含已撤回、已註銷）還沒有號碼
     （`queued`、`issuing`、被暫停、被退件或註銷重開中）→ 什麼都不建立，回 False 等原發票開立
     （裁定 R-13）。原請求因訂金涵蓋整張出貨而沒有發票（裁定 R-20）時，銷貨發票的部分是 0。
  2. 銷貨發票的部分＝請求金額扣掉 `deposit_applied`（裁定 R-24，與 `invoice_amounts` 同一套扣法）。
     `adjust.decide`：等於剩餘可折讓額且可以作廢 → 建立作廢紀錄（`einvoice_void`，`request_id`
     是這筆調整請求）；否則建立折讓（`source_kind = "sales_return"`、`source_id` 是退回單）。
  3. 每筆 `deposit_applied[i]` 在它的訂金發票上開一張折讓（不作廢：子專案 2 收到訂金發票作廢會
     沖回整筆訂金）。
  所有要用到的發票依 id 順序先鎖住（FOR UPDATE）再建立。
- `process_waiting(ctx, inv)`：開立請求的發票開出號碼時（`issuing.record_issued`，含註銷重開的
  新發票），找出等待這張發票的調整請求（`status = accepted`、還沒有任何作廢或折讓帶著它的 id），
  依請求順序以**當下**的日期逐筆處理。
- `has_records(ctx, request_id)`：這筆請求是否已經建立了作廢或折讓（撤回時用，裁定 R-14）。
"""

from typing import Any

from sqlmodel import select

from src.modules.einvoice import adjust, allowances, voiding
from src.modules.einvoice.api import _covered
from src.modules.einvoice.entity import EinvoiceAllowanceRow, EinvoiceRow, EinvoiceVoidRow
from src.modules.einvoice.request_mapping import Rejected, invoice_amounts
from src.modules.erp.invoice_requests import InvoiceRequestRow
from src.platform.context import CommandContext

SOURCE_KIND = "sales_return"
REASON = "銷貨退回 {doc_no}"
# 還沒有號碼、之後可能開出：等待
_WAIT_STATUSES = ("draft", "queued", "issuing", "rejected", "cancel_pending")
_GONE_STATUSES = ("withdrawn", "cancelled")


def has_records(ctx: CommandContext, request_id: int) -> bool:
    company_id = ctx.require_workspace().id
    for model in (EinvoiceVoidRow, EinvoiceAllowanceRow):
        found = ctx.db.execute(
            select(model.id)  # type: ignore[attr-defined]
            .where(model.company_id == company_id, model.request_id == request_id)  # type: ignore[attr-defined]
            .limit(1)
        ).first()
        if found is not None:
            return True
    return False


def _latest_invoice(ctx: CommandContext, request_id: int) -> EinvoiceRow | None:
    company_id = ctx.require_workspace().id
    return ctx.db.execute(
        select(EinvoiceRow)
        .where(
            EinvoiceRow.company_id == company_id,
            EinvoiceRow.request_id == request_id,
            EinvoiceRow.status.not_in(_GONE_STATUSES),  # type: ignore[attr-defined]
        )
        .order_by(EinvoiceRow.created_at.desc(), EinvoiceRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()


def _lock_all(ctx: CommandContext, invoices: list[EinvoiceRow]) -> None:
    from src.modules.einvoice import issuing

    for invoice_id in sorted({inv.id for inv in invoices}):
        issuing.lock_invoice(ctx, invoice_id)


def process(ctx: CommandContext, request: InvoiceRequestRow) -> bool:
    """處理一筆調整請求；回 False 表示還在等原發票開立（見模組說明）。"""
    if request.original_request_id is None:
        return False
    original = ctx.db.get(InvoiceRequestRow, request.original_request_id)
    if original is None or original.company_id != request.company_id:
        return False
    content = request.content
    deposits = [
        d for d in content.get("deposit_applied") or [] if int(d["net"]) + int(d["tax"]) > 0
    ]
    sale_inv = _latest_invoice(ctx, original.id)
    if sale_inv is None and not _covered(original):
        return False
    if sale_inv is not None and (sale_inv.status in _WAIT_STATUSES or sale_inv.number is None):
        return False
    deposit_invs: list[tuple[EinvoiceRow, dict[str, Any]]] = []
    for dep in deposits:
        dep_inv = _latest_invoice(ctx, int(dep["request_id"]))
        if dep_inv is not None and dep_inv.number is not None:
            deposit_invs.append((dep_inv, dep))
    _lock_all(ctx, [inv for inv in [sale_inv] if inv is not None] + [i for i, _ in deposit_invs])
    reason = REASON.format(doc_no=request.source_doc_no)
    if sale_inv is not None:
        _sale_part(ctx, request, sale_inv, content, deposits, reason)
    for dep_inv, dep in deposit_invs:
        net, tax = int(dep["net"]), int(dep["tax"])
        allowances.create_allowance(
            ctx,
            dep_inv,
            source_kind=SOURCE_KIND,
            source_id=request.source_id,
            request_id=request.id,
            lines=allowances.deposit_lines(ctx, dep_inv, net, tax),
            amount=net,
            tax_amount=tax,
            reason=reason,
            auto=True,
        )
    return True


def _sale_part(
    ctx: CommandContext,
    request: InvoiceRequestRow,
    inv: EinvoiceRow,
    content: dict[str, Any],
    deposits: list[dict[str, Any]],
    reason: str,
) -> None:
    amounts = invoice_amounts(content, deposits, "b2b")
    total = amounts.total_amount
    if total <= 0:
        return
    if (
        inv.status in adjust.VOIDABLE_STATUSES
        and adjust.decide(ctx.db, inv, total, ctx.now) == "void"
    ):
        voiding.request(ctx, inv, kind="void", reason=reason, request_id=request.id)
        return
    problem: Rejected | None = None
    lines: list[allowances.AllowanceLine] = []
    try:
        lines = allowances.request_lines(content, deposits)
    except Rejected as err:
        problem = err
    allowances.create_allowance(
        ctx,
        inv,
        source_kind=SOURCE_KIND,
        source_id=request.source_id,
        request_id=request.id,
        lines=lines,
        amount=sum(line.amount for line in lines),
        tax_amount=sum(line.tax for line in lines),
        reason=reason,
        auto=True,
        problem=problem,
    )


def process_waiting(ctx: CommandContext, inv: EinvoiceRow) -> None:
    """原發票開出號碼後，處理等待它的調整請求（裁定 R-13）。"""
    if inv.request_id is None or inv.request_kind != "sale":
        return
    waiting = list(
        ctx.db.execute(
            select(InvoiceRequestRow)
            .where(
                InvoiceRequestRow.company_id == inv.company_id,
                InvoiceRequestRow.kind == "adjustment",
                InvoiceRequestRow.original_request_id == inv.request_id,
                InvoiceRequestRow.status == "accepted",
            )
            .order_by(InvoiceRequestRow.id)  # type: ignore[arg-type]
        ).scalars()
    )
    for request in waiting:
        if not has_records(ctx, request.id):
            process(ctx, request)
