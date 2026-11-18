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
  `store_invoice_hooks.current().register(...)` 並寫回結果（處理器有 `enabled(ctx)` 而且回 false
  時視同沒有處理器，裁定 R-15），否則 `invoices_registered = false`；
  寫一筆 `retail.store_sale_posted`（`occurred_on` 為營業日）；
- 發票狀態為作廢（`invoice_status = voided`）的列不是銷售：不成為明細、不寫庫存，也不計入
  `gross_by_tax`、`tax_by_tax`、`payments`、`returns_total`；但照原金額寫入
  `rtl_store_sale_invoice(voided = true)` 交給處理器登錄為作廢，號碼列在事件的 `invoice_nos`；
- 作廢（`store_sale.void`）：草稿只改狀態；已過帳的先通過單據日期檢查（成本已結算的月份 409
  `period_closed`），寫反向異動與反向事件，同交易呼叫處理器的 `withdraw`，並刪除
  `rtl_store_sale_key`，同一批發票號碼或交易序號可以重新匯入。

`retail.store_sale_posted` 的 payload：`{schema: 1, warehouse_id, business_date, gross_by_tax:
{taxable, zero_rated, exempt}, tax_by_tax: {...}, invoice_nos: [...], invoice_range: {from, to} |
null, voided_invoice_nos: [...], invoices_registered, payments: {cash, card, other}, returns_total,
reversal}`（`voided_invoice_nos` 是 `invoice_nos` 中收銀機標示作廢的號碼，裁定 R-33；金額為元；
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
from src.modules.erp.common import docs, reversal
from src.modules.erp.common.visibility import can_see_cost
from src.modules.erp.costing import api as costing
from src.modules.erp.inventory import availability, bundles, ledger, lots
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


class _LotPool:
    """同一張單據內批號商品的剩餘量：先到期先出時扣掉前面明細（含組合商品展開的同一單品）
    已經挑走的數量，後面的明細不會重複挑同一批。"""

    def __init__(self, ctx: CommandContext, warehouse_id: uuid.UUID) -> None:
        self.ctx = ctx
        self.warehouse_id = warehouse_id
        # 商品 → [[批號, 剩餘量]]（先到期先出的順序）
        self._left: dict[uuid.UUID, list[list[Any]]] = {}
        self._fallback: dict[uuid.UUID, uuid.UUID | None] = {}

    def _lots(self, item_id: uuid.UUID) -> list[list[Any]]:
        if item_id not in self._left:
            company = self.ctx.require_workspace()
            rows = self.ctx.db.execute(
                lots.FEFO, {"c": company.id, "i": item_id, "w": self.warehouse_id}
            ).all()
            self._left[item_id] = [[lot_id, Decimal(have)] for lot_id, have in rows]
        return self._left[item_id]

    def _fallback_lot(self, item_id: uuid.UUID) -> uuid.UUID:
        if item_id not in self._fallback:
            self._fallback[item_id] = latest_lot(self.ctx, item_id)
        lot = self._fallback[item_id]
        if lot is None:
            raise RuntimeError("批號商品沒有任何批號（預檢應已擋下）")
        return lot

    def picks(self, item: ItemRow, qty: Decimal) -> list[tuple[uuid.UUID | None, Decimal]]:
        """(批號, 銷售數量)；`qty` 正數為賣出、負數為退貨。非批號商品不帶批號。
        退貨記在最近的批號（並加回這批的剩餘量）；賣出先到期先出，不夠的部分記在最近的批號。"""
        if not item.lot_tracked:
            return [(None, qty)]
        lots = self._lots(item.id)
        if qty < 0:
            fallback = self._fallback_lot(item.id)
            for entry in lots:
                if entry[0] == fallback:
                    entry[1] -= qty
            return [(fallback, qty)]
        picks: list[tuple[uuid.UUID | None, Decimal]] = []
        left = qty
        for entry in lots:
            if left <= 0:
                break
            take = min(entry[1], left)
            if take <= 0:
                continue
            entry[1] -= take
            picks.append((entry[0], take))
            left -= take
        if left > 0:
            fallback = self._fallback_lot(item.id)
            same = next((i for i, (lot, _) in enumerate(picks) if lot == fallback), None)
            if same is None:
                picks.append((fallback, left))
            else:
                picks[same] = (fallback, picks[same][1] + left)
        return picks


def _post_moves(ctx: CommandContext, doc: StoreSaleRow, rows: list[StoreSaleLineRow]) -> None:
    items = _items(ctx, {r.item_id for r in rows})
    pool = _LotPool(ctx, doc.warehouse_id)
    moves: list[ledger.MoveIn] = []
    for line in rows:
        item = items.get(line.item_id) or dl.any_item(ctx, line.item_id)
        bundle_id = item.id if item.item_type == "bundle" else None
        for part_id, part_qty in stock_parts(ctx, item, line.bundle_snapshot, line.qty):
            part = items.get(part_id) or dl.any_item(ctx, part_id)
            items[part_id] = part
            for lot_id, q in pool.picks(part, part_qty):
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
    """同一張發票的多列合併為一筆（依第一次出現的順序），`total` 是檔案上各列含稅金額的合計
    （作廢發票的列也照原金額計入，`voided = true`）。

    已知限制：一筆發票只記一個稅別（第一列的稅別）。同一張發票混合應稅與免稅商品時，
    稅別拆分由子專案 4 的處理器處理（`rtl_store_sale_invoice` 以發票號碼為主鍵，不分稅別）。"""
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
    # 作廢發票的列不是銷售：不成為明細、不寫庫存、不計入金額；發票紀錄照樣保留（voided）
    sales = [line for line in lines if not line.invoice_voided]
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
        for line in sales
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
    handler = _handler(ctx)
    if invoices and handler is not None:
        _write_registration(doc, handler.register(ctx, doc.id, invoices))
    docs.mark_posted(ctx, doc)
    _emit_posted(
        ctx,
        doc,
        rows,
        [inv.invoice_no for inv in invoices],
        [inv.invoice_no for inv in invoices if inv.voided],
    )
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return doc


def _handler(ctx: CommandContext) -> store_invoice_hooks.StoreInvoiceHandler | None:
    """門市發票登錄處理器；處理器說這家公司不適用（`enabled(ctx)` 為 false，例如沒有啟用電子發票，
    裁定 R-15）時視同沒有處理器。"""
    handler = store_invoice_hooks.current()
    if handler is None or not getattr(handler, "enabled", lambda _ctx: True)(ctx):
        return None
    return handler


def _write_registration(doc: StoreSaleRow, result: RegisterResult) -> None:
    doc.invoices_registered = True
    doc.registered_invoice_nos = list(result.registered)
    doc.skipped_invoice_nos = list(result.skipped)
    doc.skipped_invoice_reasons = {
        number: reason for number, reason in result.reasons.items() if number in result.skipped
    }


def _emit_posted(
    ctx: CommandContext,
    doc: StoreSaleRow,
    rows: list[StoreSaleLineRow],
    invoice_nos: list[str],
    voided_invoice_nos: list[str],
) -> int:
    """`invoice_nos` 含作廢的發票號碼，`voided_invoice_nos` 是其中作廢的（裁定 R-33）；金額只計
    明細（作廢發票的列不在明細中）。"""
    gross = gross_by_tax(rows)
    numbers = sorted(set(invoice_nos))
    payload = {
        "schema": 1,
        "warehouse_id": str(doc.warehouse_id),
        "business_date": doc.doc_date.isoformat(),
        "gross_by_tax": gross,
        "tax_by_tax": tax_by_tax(gross),
        "invoice_nos": numbers,
        "invoice_range": {"from": numbers[0], "to": numbers[-1]} if numbers else None,
        "voided_invoice_nos": sorted(set(voided_invoice_nos)),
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
    def negate(payload: dict[str, Any]) -> None:
        for key in ("gross_by_tax", "tax_by_tax", "payments"):
            payload[key] = _negate(payload.get(key))
        payload["returns_total"] = -int(payload.get("returns_total") or 0)

    return reversal.emit_reversal(ctx, doc, EVENT_TYPE, negate, doc_kind=KIND)


# --- 作廢 -------------------------------------------------------------------------------


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, StoreSaleRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        date_guard.check(ctx, doc.doc_date, KIND)
        ledger.reverse_moves(ctx, KIND, doc.id, allow_negative=True)
        _emit_reversal(ctx, doc)
        handler = _handler(ctx)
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


def _invoice(r: StoreSaleInvoiceRow) -> StoreSaleInvoice:
    return StoreSaleInvoice(
        invoice_no=r.invoice_no,
        invoice_date=r.invoice_date,
        tax_type=r.tax_type,  # type: ignore[arg-type]
        total=r.total,
        buyer_tax_id=r.buyer_tax_id,
        voided=r.voided,
    )


def invoices_of(ctx_db: Any, company_id: uuid.UUID, sale_id: uuid.UUID) -> list[StoreSaleInvoice]:
    return invoices_of_many(ctx_db, company_id, [sale_id]).get(sale_id, [])


def invoices_of_many(
    ctx_db: Any, company_id: uuid.UUID, sale_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[StoreSaleInvoice]]:
    """多張門市銷售單的發票（一次查詢），依發票號碼排序。"""
    if not sale_ids:
        return {}
    stmt = (
        select(StoreSaleInvoiceRow)
        .where(StoreSaleInvoiceRow.workspace_id == company_id)
        .where(StoreSaleInvoiceRow.store_sale_id.in_(sale_ids))  # type: ignore[attr-defined]
        .order_by(StoreSaleInvoiceRow.invoice_no)
    )
    out: dict[uuid.UUID, list[StoreSaleInvoice]] = {}
    for r in ctx_db.execute(stmt).scalars():
        out.setdefault(r.store_sale_id, []).append(_invoice(r))
    return out


def lock_unregistered(ctx: CommandContext, sale_id: uuid.UUID) -> list[StoreSaleInvoice] | None:
    """以 `FOR UPDATE` 鎖住門市銷售單，在鎖內重新確認仍是已過帳、還沒登錄發票而且有發票：是的話
    回傳它的發票，否則 None（例如同時被作廢、或另一個補登已經做完）。鎖的順序與作廢相同：
    門市銷售單 → 發票。"""
    company = ctx.require_workspace()
    doc = ctx.db.execute(
        select(StoreSaleRow)
        .where(StoreSaleRow.workspace_id == company.id, StoreSaleRow.id == sale_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if doc is None or doc.status != docs.POSTED or doc.invoices_registered:
        return None
    invoices = invoices_of(ctx.db, company.id, sale_id)
    return invoices or None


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
            "skipped_invoice_reasons": dict(doc.skipped_invoice_reasons),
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
    if can_see_cost(ctx):
        # 賣出列的成本為正、退貨列為負；毛利 = 未稅金額 − 成本合計
        costs, total_cost = costing.doc_costs(
            ctx.db,
            company.id,
            KIND,
            doc,
            [r.id for r in rows],
            ("store_sale", "store_return"),
            sign=-1,
        )
        for line, cost in zip(data["lines"], costs, strict=True):
            line["cost_minor"] = cost
        net_cents = int(data["net"]) * 100
        data["total_cost_minor"] = total_cost
        data["gross_margin_minor"] = net_cents - total_cost if total_cost is not None else None
    return data


def summary(ctx: CommandContext, doc: StoreSaleRow) -> dict[str, Any]:
    names = dl.Names(ctx).load(set(), {doc.warehouse_id})
    data = dl.summary(doc, names.warehouse_name(doc.warehouse_id))
    data["total"] = totals(lines_of(ctx, doc))["total"]
    return data
