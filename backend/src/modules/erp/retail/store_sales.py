"""門市銷售單（`RS`／`rtl_store_sale`，子專案 2 §5.12）：由門市銷售匯入建立並直接過帳。

- 表頭 `warehouse_id`（門市倉）、`business_date`（= `doc_date`）、`batch_id`、
  `invoices_registered`、`registered_invoice_nos`、`skipped_invoice_nos`、
  `payments`（`{cash, card, other}`，元；檔案沒有付款方式的列記在 `cash`）；
- 明細 `item_id`、`qty`（負數為退貨）、`amount`（含稅元）、`tax_type`、`invoice_no`、`txn_no`、
  `member_id`、`payment`、`bundle_snapshot`；
- 過帳（`post_lines`）：每列寫 `store_sale`／`store_return`（`allow_negative=True`，負庫存由匯入的
  預檢以 warning 提示）；組合商品依快照展開成各單品；批號商品出庫先到期先出，不夠的部分與退貨
  記在該商品最近的批號；勞務沒有庫存異動。依稅別以 `split_inclusive` 拆出稅額（單據層級）。
  同一張發票的多列合併為一筆 `rtl_store_sale_invoice`；有發票且有門市發票登錄處理器時呼叫
  `store_invoice_hooks.current().register(...)` 並寫回結果，否則 `invoices_registered = false`；
  寫一筆 `retail.store_sale_posted`（`occurred_on` 為營業日）；
- 作廢（`store_sale.void`）：草稿只改狀態；已過帳的先通過單據日期檢查（成本已結算的月份 409
  `period_closed`），寫反向異動與反向事件，同交易呼叫處理器的 `withdraw`，並刪除
  `rtl_store_sale_key`，同一批發票號碼或交易序號可以重新匯入。

`retail.store_sale_posted` 的 payload：`{schema: 1, warehouse_id, business_date, gross_by_tax:
{taxable, zero_rated, exempt}, tax_by_tax: {...}, invoice_nos: [...], invoice_range: {from, to} |
null, invoices_registered, payments: {cash, card, other}, returns_total, reversal}`（金額為元；
`returns_total` 是退貨列的含稅金額合計，正數）。作廢的反向事件金額取負、`reversal: true`。
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select, text

from src.core.problem import Problem
from src.core.tax import TAX_TYPES, split_inclusive
from src.modules.erp import date_guard, store_invoice_hooks
from src.modules.erp.common import docs
from src.modules.erp.inventory import availability, bundles, ledger
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.retail.entity import (
    StoreSaleInvoiceRow,
    StoreSaleKeyRow,
    StoreSaleLineRow,
    StoreSaleRow,
)
from src.modules.erp.store_invoice_hooks import RegisterResult, StoreSaleInvoice
from src.platform import audit, events
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow

KIND = "rtl_store_sale"
PREFIX = "store_sale"
EVENT_TYPE = "retail.store_sale_posted"
PAYMENTS = ("cash", "card", "other")
PAYMENT_LABELS = {"cash": "現金", "card": "刷卡", "other": "其他"}

docs.register_doc_table(KIND, StoreSaleRow, code="RS", label="門市銷售單", action_prefix=PREFIX)
audit.register_table(KIND, ("doc_date", "status", "warehouse_id", "void_reason"))


# --- 過帳 -------------------------------------------------------------------------------


@dataclass
class SaleLine:
    """一列門市銷售（匯入檔的一列，已比對商品與會員）。"""

    row_no: int
    item: ItemRow
    qty: Decimal
    amount: int
    invoice_no: str | None = None
    invoice_date: date | None = None
    txn_no: str | None = None
    member_id: uuid.UUID | None = None
    payment: str | None = None
    buyer_tax_id: str | None = None
    invoice_voided: bool = False
    bundle_snapshot: list[dict[str, Any]] | None = field(default=None)


def stock_parts(
    ctx: CommandContext, item: ItemRow, snapshot: list[dict[str, Any]] | None, qty: Decimal
) -> list[tuple[uuid.UUID, Decimal]]:
    """一列要寫庫存的 (單品 id, 數量)：組合商品依快照展開，勞務沒有。"""
    if item.item_type == "service":
        return []
    if item.item_type == "bundle":
        return bundles.expand(snapshot or [], qty)
    return [(item.id, qty)]


def latest_lot(ctx: CommandContext, item_id: uuid.UUID) -> uuid.UUID | None:
    """商品最近建立的批號（門市先賣後補或退貨時記在這一批）。"""
    company = ctx.require_workspace()
    return ctx.db.execute(
        text(
            "SELECT id FROM inv_lot WHERE workspace_id = :c AND item_id = :i "
            "ORDER BY received_on DESC, created_at DESC, lot_no DESC LIMIT 1"
        ),
        {"c": company.id, "i": item_id},
    ).scalar_one_or_none()


_FEFO = text(
    "SELECT l.id, b.qty FROM inv_balance b "
    "JOIN inv_lot l ON l.workspace_id = b.workspace_id AND l.id::text = b.lot_key "
    "WHERE b.workspace_id = :c AND b.item_id = :i AND b.warehouse_id = :w AND b.qty > 0 "
    "ORDER BY l.expiry_date ASC NULLS LAST, l.received_on, l.created_at, l.lot_no"
)


def _lot_picks(
    ctx: CommandContext, item: ItemRow, warehouse_id: uuid.UUID, qty: Decimal
) -> list[tuple[uuid.UUID | None, Decimal]]:
    """(批號, 銷售數量)；`qty` 正數為賣出、負數為退貨。非批號商品不帶批號。"""
    if not item.lot_tracked:
        return [(None, qty)]
    fallback = latest_lot(ctx, item.id)
    if qty < 0:
        if fallback is None:
            raise RuntimeError("批號商品沒有任何批號（預檢應已擋下）")
        return [(fallback, qty)]
    company = ctx.require_workspace()
    picks: list[tuple[uuid.UUID | None, Decimal]] = []
    left = qty
    for lot_id, have in ctx.db.execute(
        _FEFO, {"c": company.id, "i": item.id, "w": warehouse_id}
    ).all():
        if left <= 0:
            break
        take = min(Decimal(have), left)
        picks.append((lot_id, take))
        left -= take
    if left > 0:
        if fallback is None:
            raise RuntimeError("批號商品沒有任何批號（預檢應已擋下）")
        same = next((i for i, (lot, _) in enumerate(picks) if lot == fallback), None)
        if same is None:
            picks.append((fallback, left))
        else:
            picks[same] = (fallback, picks[same][1] + left)
    return picks


def _post_moves(ctx: CommandContext, doc: StoreSaleRow, rows: list[StoreSaleLineRow]) -> None:
    items = _items(ctx, {r.item_id for r in rows})
    moves: list[ledger.MoveIn] = []
    for line in rows:
        item = items.get(line.item_id) or dl.any_item(ctx, line.item_id)
        bundle_id = item.id if item.item_type == "bundle" else None
        for part_id, part_qty in stock_parts(ctx, item, line.bundle_snapshot, line.qty):
            part = items.get(part_id) or dl.any_item(ctx, part_id)
            items[part_id] = part
            for lot_id, q in _lot_picks(ctx, part, doc.warehouse_id, part_qty):
                moves.append(
                    ledger.MoveIn(
                        item_id=part.id,
                        warehouse_id=doc.warehouse_id,
                        qty=-q,
                        move_kind="store_sale" if q > 0 else "store_return",
                        doc_kind=KIND,
                        doc_id=doc.id,
                        doc_line_id=line.id,
                        doc_date=doc.doc_date,
                        lot_id=lot_id,
                        bundle_item_id=bundle_id,
                    )
                )
    ledger.post_moves(ctx, moves, allow_negative=True)


def _items(ctx: CommandContext, ids: set[uuid.UUID]) -> dict[uuid.UUID, ItemRow]:
    if not ids:
        return {}
    company = ctx.require_workspace()
    stmt = select(ItemRow).where(ItemRow.workspace_id == company.id, ItemRow.id.in_(ids))
    return {r.id: r for r in ctx.db.execute(stmt).scalars()}


def _invoices(doc: StoreSaleRow, lines: list[SaleLine]) -> list[StoreSaleInvoice]:
    """同一張發票的多列合併為一筆（依第一次出現的順序）。稅別取第一列的稅別。"""
    grouped: dict[str, StoreSaleInvoice] = {}
    for line in lines:
        if not line.invoice_no:
            continue
        current = grouped.get(line.invoice_no)
        if current is None:
            grouped[line.invoice_no] = StoreSaleInvoice(
                invoice_no=line.invoice_no,
                invoice_date=line.invoice_date or doc.doc_date,
                tax_type=line.item.tax_type,  # type: ignore[arg-type]
                total=line.amount,
                buyer_tax_id=line.buyer_tax_id,
                voided=line.invoice_voided,
            )
        else:
            grouped[line.invoice_no] = StoreSaleInvoice(
                invoice_no=current.invoice_no,
                invoice_date=current.invoice_date,
                tax_type=current.tax_type,
                total=current.total + line.amount,
                buyer_tax_id=current.buyer_tax_id or line.buyer_tax_id,
                voided=current.voided or line.invoice_voided,
            )
    return list(grouped.values())


def payments_of(rows: list[StoreSaleLineRow]) -> dict[str, int]:
    out = dict.fromkeys(PAYMENTS, 0)
    for r in rows:
        out[r.payment or "cash"] += r.amount
    return out


def gross_by_tax(rows: list[StoreSaleLineRow]) -> dict[str, int]:
    out = dict.fromkeys(TAX_TYPES, 0)
    for r in rows:
        out[r.tax_type] += r.amount
    return out


def tax_by_tax(gross: dict[str, int]) -> dict[str, int]:
    return {t: split_inclusive(total, t)[1] for t, total in gross.items()}  # type: ignore[arg-type]


def post_sale(
    ctx: CommandContext,
    *,
    warehouse_id: uuid.UUID,
    business_date: date,
    batch_id: uuid.UUID | None,
    lines: list[SaleLine],
) -> StoreSaleRow:
    """建立並過帳一張門市銷售單（見模組說明），回傳單據。"""
    date_guard.check(ctx, business_date, KIND)
    doc = docs.new_doc(
        ctx,
        StoreSaleRow,
        doc_date=business_date,
        warehouse_id=warehouse_id,
        batch_id=batch_id,
        payments={},
    )
    ctx.db.add(doc)
    ctx.db.flush()
    rows = [
        StoreSaleLineRow(
            workspace_id=doc.workspace_id,
            doc_id=doc.id,
            line_no=0,
            row_no=line.row_no,
            item_id=line.item.id,
            qty=line.qty,
            amount=line.amount,
            tax_type=line.item.tax_type,
            invoice_no=line.invoice_no,
            txn_no=line.txn_no,
            member_id=line.member_id,
            payment=line.payment,
            bundle_snapshot=line.bundle_snapshot,
        )
        for line in lines
    ]
    docs.replace_lines(ctx, StoreSaleLineRow, doc, rows)
    _post_moves(ctx, doc, rows)
    doc.payments = payments_of(rows)
    invoices = _invoices(doc, lines)
    for inv in invoices:
        ctx.db.add(
            StoreSaleInvoiceRow(
                workspace_id=doc.workspace_id,
                store_sale_id=doc.id,
                invoice_no=inv.invoice_no,
                invoice_date=inv.invoice_date,
                tax_type=inv.tax_type,
                total=inv.total,
                buyer_tax_id=inv.buyer_tax_id,
                voided=inv.voided,
            )
        )
    ctx.db.flush()
    handler = store_invoice_hooks.current()
    if invoices and handler is not None:
        _write_registration(doc, handler.register(ctx, doc.id, invoices))
    docs.mark_posted(ctx, doc)
    _emit_posted(ctx, doc, rows)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return doc


def _write_registration(doc: StoreSaleRow, result: RegisterResult) -> None:
    doc.invoices_registered = True
    doc.registered_invoice_nos = list(result.registered)
    doc.skipped_invoice_nos = list(result.skipped)


def _emit_posted(ctx: CommandContext, doc: StoreSaleRow, rows: list[StoreSaleLineRow]) -> int:
    gross = gross_by_tax(rows)
    numbers = sorted({r.invoice_no for r in rows if r.invoice_no})
    payload = {
        "schema": 1,
        "warehouse_id": str(doc.warehouse_id),
        "business_date": doc.doc_date.isoformat(),
        "gross_by_tax": gross,
        "tax_by_tax": tax_by_tax(gross),
        "invoice_nos": numbers,
        "invoice_range": {"from": numbers[0], "to": numbers[-1]} if numbers else None,
        "invoices_registered": doc.invoices_registered,
        "payments": payments_of(rows),
        "returns_total": -sum(r.amount for r in rows if r.qty < 0),
        "reversal": False,
    }
    return events.emit(ctx, EVENT_TYPE, dl.doc_ref(doc), payload, occurred_on=doc.doc_date)


def _negate(values: Any) -> Any:
    if isinstance(values, dict):
        return {k: -v for k, v in values.items()}
    return values


def _emit_reversal(ctx: CommandContext, doc: StoreSaleRow) -> int | None:
    company = ctx.require_workspace()
    original = ctx.db.execute(
        select(BusinessEventRow)
        .where(BusinessEventRow.company_id == company.id)
        .where(BusinessEventRow.event_type == EVENT_TYPE)
        .where(BusinessEventRow.doc_kind == KIND)
        .where(BusinessEventRow.doc_id == doc.id)
        .where(BusinessEventRow.reverses_event_id.is_(None))  # type: ignore[union-attr]
        .order_by(BusinessEventRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()
    if original is None:
        return None
    payload = dict(original.payload)
    for key in ("gross_by_tax", "tax_by_tax", "payments"):
        payload[key] = _negate(payload.get(key))
    payload["returns_total"] = -int(payload.get("returns_total") or 0)
    payload["reversal"] = True
    return events.emit(
        ctx,
        EVENT_TYPE,
        dl.doc_ref(doc),
        payload,
        reverses_event_id=original.id,
        occurred_on=doc.doc_date,
    )


# --- 作廢 -------------------------------------------------------------------------------


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, StoreSaleRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        date_guard.check(ctx, doc.doc_date, KIND)
        ledger.reverse_moves(ctx, KIND, doc.id, allow_negative=True)
        _emit_reversal(ctx, doc)
        handler = store_invoice_hooks.current()
        if handler is not None and _has_invoices(ctx, doc):
            handler.withdraw(ctx, doc.id)
        ctx.db.execute(
            delete(StoreSaleKeyRow)
            .where(StoreSaleKeyRow.company_id == doc.workspace_id)  # type: ignore[arg-type]
            .where(StoreSaleKeyRow.store_sale_id == doc.id)  # type: ignore[arg-type]
            .execution_options(synchronize_session=False)
        )
    docs.mark_voided(ctx, doc, reason)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def _has_invoices(ctx: CommandContext, doc: StoreSaleRow) -> bool:
    stmt = (
        select(StoreSaleInvoiceRow.invoice_no)
        .where(StoreSaleInvoiceRow.workspace_id == doc.workspace_id)
        .where(StoreSaleInvoiceRow.store_sale_id == doc.id)
        .limit(1)
    )
    return ctx.db.execute(stmt).first() is not None


def _void_state(ctx: CommandContext, doc: StoreSaleRow) -> dict[str, Any]:
    if doc.status not in (docs.DRAFT, docs.POSTED):
        return docs.void_out([], allowed_status=False)
    if doc.status == docs.POSTED:
        try:
            date_guard.check(ctx, doc.doc_date, KIND)
        except Problem as problem:
            return docs.void_out([docs.VoidBlocker(problem.message)])
    return docs.void_out([])


# --- 發票（子專案 4） ---------------------------------------------------------------------


def invoices_of(ctx_db: Any, company_id: uuid.UUID, sale_id: uuid.UUID) -> list[StoreSaleInvoice]:
    stmt = (
        select(StoreSaleInvoiceRow)
        .where(StoreSaleInvoiceRow.workspace_id == company_id)
        .where(StoreSaleInvoiceRow.store_sale_id == sale_id)
        .order_by(StoreSaleInvoiceRow.invoice_no)
    )
    return [
        StoreSaleInvoice(
            invoice_no=r.invoice_no,
            invoice_date=r.invoice_date,
            tax_type=r.tax_type,  # type: ignore[arg-type]
            total=r.total,
            buyer_tax_id=r.buyer_tax_id,
            voided=r.voided,
        )
        for r in ctx_db.execute(stmt).scalars()
    ]


def record_registration(ctx: CommandContext, sale_id: object, result: RegisterResult) -> None:
    doc = docs.load(ctx, StoreSaleRow, sale_id)
    _write_registration(doc, result)
    docs.touch(ctx, doc)


# --- 輸出 -------------------------------------------------------------------------------


def lines_of(ctx: CommandContext, doc: StoreSaleRow) -> list[StoreSaleLineRow]:
    return dl.lines_of(ctx, StoreSaleLineRow, doc)


def totals(rows: list[StoreSaleLineRow]) -> dict[str, str]:
    gross = gross_by_tax(rows)
    tax = sum(tax_by_tax(gross).values())
    total = sum(gross.values())
    return {"net": str(total - tax), "tax": str(tax), "total": str(total)}


def out(ctx: CommandContext, doc: StoreSaleRow) -> dict[str, Any]:
    rows = lines_of(ctx, doc)
    names = dl.Names(ctx).load({r.item_id for r in rows}, {doc.warehouse_id})
    data = docs.header_out(
        doc,
        lines=[
            {
                "id": str(r.id),
                "line_no": r.line_no,
                "row_no": r.row_no,
                **names.item(r.item_id),
                "qty": dl.fmt(r.qty),
                "amount": r.amount,
                "tax_type": r.tax_type,
                "invoice_no": r.invoice_no,
                "txn_no": r.txn_no,
                "member_id": str(r.member_id) if r.member_id else None,
                "payment": r.payment,
                "payment_label": PAYMENT_LABELS.get(r.payment) if r.payment else None,
                "bundle_snapshot": r.bundle_snapshot,
            }
            for r in rows
        ],
        flow=[],
        void=_void_state(ctx, doc),
        next_action=None,
    )
    company = ctx.require_workspace()
    data.update(totals(rows))
    data.update(
        {
            "warehouse_id": str(doc.warehouse_id),
            "warehouse_name": names.warehouse_name(doc.warehouse_id),
            "business_date": doc.doc_date.isoformat(),
            "batch_id": str(doc.batch_id) if doc.batch_id else None,
            "invoices_registered": doc.invoices_registered,
            "registered_invoice_nos": list(doc.registered_invoice_nos),
            "skipped_invoice_nos": list(doc.skipped_invoice_nos),
            "payments": {k: int(doc.payments.get(k, 0)) for k in PAYMENTS},
            "invoices": [
                {
                    "invoice_no": i.invoice_no,
                    "invoice_date": i.invoice_date.isoformat(),
                    "tax_type": i.tax_type,
                    "total": i.total,
                    "buyer_tax_id": i.buyer_tax_id,
                    "voided": i.voided,
                }
                for i in invoices_of(ctx.db, company.id, doc.id)
            ],
        }
    )
    return data


def summary(ctx: CommandContext, doc: StoreSaleRow) -> dict[str, Any]:
    names = dl.Names(ctx).load(set(), {doc.warehouse_id})
    data = dl.summary(doc, names.warehouse_name(doc.warehouse_id))
    data["total"] = totals(lines_of(ctx, doc))["total"]
    return data
