"""子專案 2 `adjustment` 請求（銷貨退回、純折讓）的處理（細部設計 §5.9 第 1 點；Task 5）。

- `process(ctx, request) -> bool`：在子專案 2 過帳的同一個交易（`accept`）或原發票開立的交易
  （`process_waiting`）內執行，**不拋錯**（資料問題建立 `rejected` 的折讓等人處理，裁定 R-31）。
  1. 要用到的發票——原開立請求（`original_request_id`）的發票與 `deposit_applied` 每筆訂金
     請求的發票（各取最新一張，不含已撤回、已註銷）——只要有一張還沒有號碼、或正在處理
     （`queued`、`issuing`、被暫停、被退件、註銷或作廢中）→ 整筆什麼都不建立，回 False，等
     那張發票開出或回到已開立（裁定 R-13；訂金發票同樣等待，修正回合 I-2，絕不略過或建成
     退件）。原請求因訂金涵蓋整張出貨而沒有發票（裁定 R-20）時，銷貨發票的部分是 0。
  2. 銷貨發票的部分＝請求金額扣掉 `deposit_applied`（裁定 R-24，與 `invoice_amounts` 同一套扣法）。
     `adjust.decide`：等於剩餘可折讓額且可以作廢 → 建立作廢紀錄（`einvoice_void`，`request_id`
     是這筆調整請求）；否則建立折讓（`source_kind = "sales_return"`、`source_id` 是退回單）。
  3. 每筆 `deposit_applied[i]` 在它的訂金發票上開一張折讓（不作廢：子專案 2 收到訂金發票作廢會
     沖回整筆訂金）。
  所有要用到的發票依 id 順序先鎖住（FOR UPDATE）再建立。
- `process_waiting(ctx, inv)`：發票開出號碼時（`issuing.record_issued`，含註銷重開的新發票）、
  或註銷被退件回到已開立時，找出等待這張發票的調整請求並依請求順序以**當下**的日期逐筆處理：
  銷貨發票找 `original_request_id` 是它的請求，訂金發票找 `deposit_applied` 含它的請求；
  只處理 `status = accepted` 而且還沒有任何有效紀錄的請求。
- `redo_sale_part(ctx, request, inv)`：作廢已過期限沒有送出、或被加值中心退件時，把這筆退回在
  銷貨發票上的部分改開成折讓（不再嘗試作廢，結果是全額折讓）。
- `has_records(ctx, request_id)`：這筆請求是否已經建立了作廢或折讓（撤回的紀錄、被退件的作廢
  不算）。
- `withdraw(ctx, request_id)`（裁定 R-14 與其補充）：沒有紀錄 → `withdrawn`；紀錄全部是確定沒有
  開出的 `rejected`（`needs_query = false`）→ 把它們改成 `withdrawn`、回 `withdrawn`；否則
  `too_late`。先依 id 順序鎖發票，再鎖紀錄。
"""

from typing import Any, Literal

from sqlalchemy import text
from sqlmodel import select

from src.modules.einvoice import adjust, allowances, issuing, voiding
from src.modules.einvoice.api import covered
from src.modules.einvoice.entity import EinvoiceAllowanceRow, EinvoiceRow, EinvoiceVoidRow
from src.modules.einvoice.request_mapping import Rejected, invoice_amounts
from src.modules.erp.invoice_requests import InvoiceRequestRow
from src.platform.context import CommandContext

SOURCE_KIND = "sales_return"
REASON = "銷貨退回 {doc_no}"
WITHDRAWN = "withdrawn"
# 還沒有號碼或正在處理、之後會開出或回到已開立：等待
_WAIT_STATUSES = ("draft", "queued", "issuing", "rejected", "cancel_pending", "void_pending")
_GONE_STATUSES = ("withdrawn", "cancelled")
_RECORD_MODELS = (EinvoiceVoidRow, EinvoiceAllowanceRow)


def _records(ctx: CommandContext, request_id: int, *, lock: bool = False) -> list[Any]:
    company_id = ctx.require_workspace().id
    out: list[Any] = []
    for model in _RECORD_MODELS:
        stmt = (
            select(model)
            .where(
                model.company_id == company_id,  # type: ignore[attr-defined]
                model.request_id == request_id,  # type: ignore[attr-defined]
                model.status != WITHDRAWN,  # type: ignore[attr-defined]
            )
            .order_by(model.id)  # type: ignore[attr-defined]
        )
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        out.extend(ctx.db.execute(stmt).scalars())
    return out


def _effective(record: Any) -> bool:
    """被加值中心退件的作廢紀錄不算這筆請求的有效紀錄（發票已回到已開立，SP4 最終審查 I-1）。"""
    return not (isinstance(record, EinvoiceVoidRow) and record.status == "rejected")


def has_records(ctx: CommandContext, request_id: int) -> bool:
    return any(_effective(r) for r in _records(ctx, request_id))


def withdraw(ctx: CommandContext, request_id: int) -> Literal["withdrawn", "too_late"]:
    records = _records(ctx, request_id)
    if not records:
        return "withdrawn"
    for invoice_id in sorted({r.invoice_id for r in records}):
        issuing.lock_invoice(ctx, invoice_id)
    records = _records(ctx, request_id, lock=True)
    if any(r.status != "rejected" or r.needs_query for r in records):
        return "too_late"
    for r in records:
        r.status = WITHDRAWN
        r.updated_at = ctx.now
        r.row_version += 1
        ctx.db.add(r)
    ctx.db.flush()
    return "withdrawn"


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


def _waiting(inv: EinvoiceRow | None) -> bool:
    return inv is None or inv.number is None or inv.status in _WAIT_STATUSES


def process(ctx: CommandContext, request: InvoiceRequestRow) -> bool:
    """處理一筆調整請求；回 False 表示還在等發票開立（見模組說明）。"""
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
    if sale_inv is None and not covered(original):
        return False
    if sale_inv is not None and _waiting(sale_inv):
        return False
    deposit_invs: list[tuple[EinvoiceRow, dict[str, Any]]] = []
    for dep in deposits:
        dep_inv = _latest_invoice(ctx, int(dep["request_id"]))
        if dep_inv is None or _waiting(dep_inv):
            return False
        deposit_invs.append((dep_inv, dep))
    invoices = [inv for inv in [sale_inv] if inv is not None] + [i for i, _ in deposit_invs]
    for invoice_id in sorted({inv.id for inv in invoices}):
        issuing.lock_invoice(ctx, invoice_id)
    # 鎖住後再確認一次（lock_invoice 讀回最新的值）
    if any(_waiting(inv) for inv in invoices):
        return False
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
    *,
    allowance_only: bool = False,
) -> None:
    amounts = invoice_amounts(content, deposits, "b2b")
    total = amounts.total_amount
    if total <= 0:
        return
    if (
        not allowance_only
        and inv.status in adjust.VOIDABLE_STATUSES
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


def redo_sale_part(ctx: CommandContext, request: InvoiceRequestRow, inv: EinvoiceRow) -> None:
    """作廢沒有完成（已過作廢期限、或被加值中心退件）後，把這筆退回在銷貨發票 `inv` 上的部分
    改開成折讓（修正回合 2 RI-1、SP4 最終審查 I-1；不再嘗試作廢，被退件的作廢重送一樣會被退）；
    訂金發票上的折讓維持原樣。`inv` 上已經有這筆退回的有效紀錄時不做。呼叫端已鎖住 `inv`。"""
    if any(r.invoice_id == inv.id and _effective(r) for r in _records(ctx, request.id)):
        return
    content = request.content
    deposits = [
        d for d in content.get("deposit_applied") or [] if int(d["net"]) + int(d["tax"]) > 0
    ]
    reason = REASON.format(doc_no=request.source_doc_no)
    _sale_part(ctx, request, inv, content, deposits, reason, allowance_only=True)


_WAITING_FOR_DEPOSIT = text(
    "SELECT id FROM evt_invoice_request "
    "WHERE company_id = :c AND kind = 'adjustment' AND status = 'accepted' "
    "AND content -> 'deposit_applied' @> CAST(:dep AS jsonb) ORDER BY id"
)


def process_waiting(ctx: CommandContext, inv: EinvoiceRow) -> None:
    """發票開出（或回到已開立）後，處理等待它的調整請求（裁定 R-13、修正回合 I-2）。"""
    if inv.request_id is None:
        return
    if inv.request_kind == "sale":
        ids = list(
            ctx.db.execute(
                select(InvoiceRequestRow.id)
                .where(
                    InvoiceRequestRow.company_id == inv.company_id,
                    InvoiceRequestRow.kind == "adjustment",
                    InvoiceRequestRow.original_request_id == inv.request_id,
                    InvoiceRequestRow.status == "accepted",
                )
                .order_by(InvoiceRequestRow.id)  # type: ignore[arg-type]
            ).scalars()
        )
    elif inv.request_kind == "deposit":
        dep = f'[{{"request_id": {int(inv.request_id)}}}]'
        ids = [
            int(r)
            for r in ctx.db.execute(
                _WAITING_FOR_DEPOSIT, {"c": inv.company_id, "dep": dep}
            ).scalars()
        ]
    else:
        return
    for request_id in ids:
        request = ctx.db.get(InvoiceRequestRow, request_id)
        if request is not None and not has_records(ctx, request_id):
            process(ctx, request)
