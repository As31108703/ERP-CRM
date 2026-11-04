"""進貨退出單（`PR`／`pur_return`，子專案 2 §5.5）。

- 一張退出單對應一張已過帳的進貨單：`{receipt_id}` 或 `{source_kind: "pur_receipt", source_id}`
  （兩者都給時必須相同）；沒有給明細時帶入進貨單每一列「已進 − 已退」的數量（庫存單位）；
- 明細 `{receipt_line_id, qty, unit?, item_id?, warehouse_id?, lot_id? | lot_no?}`：必須指定原進貨
  明細；單價、稅別、折扣沿用原明細；倉庫與批號預設是原明細的，批號商品可以改成這項商品既有的
  批號（找不到 404 `lot_missing`）；
- 退出數量（庫存單位）≤ 已進 − 已退（已過帳的其他退出單），否則 422 `return_qty_exceeds`；
  明細輸出 `received_qty`、`returned_qty`（庫存單位，`returned_qty` 不含這張）；
- 過帳：庫存商品寫 `purchase_return` 異動（負數量），
  `inflow_value_minor = −round_half_up(原列未稅分 × 退出庫存數量 ÷ 原列庫存數量)`，
  並寫一筆 `purchasing.return_posted`（金額為正數，另帶 `receipt_id`；發票欄位是原進貨單的）；
- 作廢：草稿只改狀態；已過帳的寫反向異動與反向事件。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from src.core.problem import Problem
from src.core.twd import round_half_up
from src.modules.erp import date_guard
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import availability, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.purchasing import lines, receipts
from src.modules.erp.purchasing.entity import (
    ReceiptLineRow,
    ReceiptRow,
    ReturnLineRow,
    ReturnRow,
)
from src.platform import audit, events
from src.platform.context import CommandContext
from src.platform.records import parse_id

KIND = "pur_return"
PREFIX = "purchase_return"
EVENT_TYPE = "purchasing.return_posted"
HEADER_KEYS = {"doc_date", "notes", "lines"}
CREATE_KEYS = HEADER_KEYS | {"receipt_id", "source_kind", "source_id"}
LINE_KEYS = lines.LINE_KEYS | {"receipt_line_id"}

docs.register_doc_table(KIND, ReturnRow, code="PR", label="進貨退出單", action_prefix=PREFIX)
audit.register_table(KIND, ("doc_date", "status", "notes", "receipt_id", "void_reason"))
audit.register_table("pur_return_line", ("receipt_line_id", "item_id", "qty", "unit", "lot_id"))


def _exceeds(line: ReceiptLineRow, received: Decimal, returned: Decimal) -> Problem:
    left = received - returned
    return Problem(
        422,
        "return_qty_exceeds",
        f"第 {line.line_no} 列最多可退 {format_qty(left)}（已進貨 {format_qty(received)}，"
        f"已退出 {format_qty(returned)}）",
        detail={
            "receipt_line_id": str(line.id),
            "received_qty": format_qty(received),
            "returned_qty": format_qty(returned),
            "max_qty": format_qty(left),
        },
    )


def returned_qty(
    ctx: CommandContext, line_ids: list[uuid.UUID], exclude: uuid.UUID | None
) -> dict[uuid.UUID, Decimal]:
    """原進貨明細已退出的庫存數量（已過帳的退出單，不含 `exclude` 這張）。"""
    if not line_ids:
        return {}
    company = ctx.require_workspace()
    stmt = (
        select(ReturnLineRow.receipt_line_id, func.sum(ReturnLineRow.stock_qty))
        .join(
            ReturnRow,
            (ReturnRow.workspace_id == ReturnLineRow.workspace_id)
            & (ReturnRow.id == ReturnLineRow.doc_id),
        )
        .where(ReturnLineRow.workspace_id == company.id)
        .where(ReturnLineRow.receipt_line_id.in_(line_ids))  # type: ignore[attr-defined]
        .where(ReturnRow.status == docs.POSTED)
        .group_by(ReturnLineRow.receipt_line_id)
    )
    if exclude is not None:
        stmt = stmt.where(ReturnRow.id != exclude)
    return {i: Decimal(q) for i, q in ctx.db.execute(stmt).all()}


def _receipt(ctx: CommandContext, value: object) -> ReceiptRow:
    receipt = docs.load(ctx, ReceiptRow, value)
    docs.require_status(receipt, docs.POSTED, verb="開進貨退出單")
    return receipt


def _check_limits(
    ctx: CommandContext,
    source: dict[uuid.UUID, ReceiptLineRow],
    rows: list[ReturnLineRow],
    exclude: uuid.UUID | None,
) -> None:
    wanted: dict[uuid.UUID, Decimal] = {}
    for r in rows:
        wanted[r.receipt_line_id] = wanted.get(r.receipt_line_id, Decimal(0)) + r.stock_qty
    done = returned_qty(ctx, list(wanted), exclude)
    for line_id, qty in wanted.items():
        src = source[line_id]
        received = Decimal(src.stock_qty)
        returned = done.get(line_id, Decimal(0))
        if qty > received - returned:
            raise _exceeds(src, received, returned)


def _price_for(src: ReceiptLineRow, item: ItemRow, unit: str) -> int:
    if src.unit == unit:
        return src.unit_price_minor
    if unit == "stock":
        return round_half_up(Decimal(src.unit_price_minor) / item.purchase_factor)
    return src.unit_price_minor * item.purchase_factor


def _lines(
    ctx: CommandContext,
    raw_lines: list[dict[str, Any]],
    source: dict[uuid.UUID, ReceiptLineRow],
) -> list[ReturnLineRow]:
    out: list[ReturnLineRow] = []
    for raw in raw_lines:
        dl.only_keys(raw, LINE_KEYS)
        line_id = parse_id(raw.get("receipt_line_id"))
        src = source.get(line_id) if line_id is not None else None
        if src is None:
            raise dl.payload_invalid("每一列都要指定這張進貨單的明細")
        if raw.get("item_id") not in (None, "") and str(raw.get("item_id")) != str(src.item_id):
            raise dl.payload_invalid("退出的商品必須與進貨明細相同")
        item = dl.any_item(ctx, src.item_id)
        unit = lines.unit_of(raw.get("unit"))
        q, stock_q = lines.quantities(item, raw.get("qty"), unit)
        house = src.warehouse_id
        lot_id = src.lot_id
        if lines.stocked(item):
            if raw.get("warehouse_id") not in (None, ""):
                house = dl.warehouse(ctx, raw.get("warehouse_id")).id
            if item.lot_tracked:
                lot_id = lots.outbound_lot(ctx, item, raw) or src.lot_id
            else:
                lot_id = None
        out.append(
            ReturnLineRow(
                workspace_id=item.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                source_line_id=src.id,
                receipt_line_id=src.id,
                item_id=item.id,
                description=src.description,
                qty=q,
                unit=unit,
                stock_qty=stock_q,
                unit_price_minor=_price_for(src, item, unit),
                discount_pct=src.discount_pct,
                tax_type=src.tax_type,
                warehouse_id=house,
                lot_id=lot_id,
            )
        )
    return out


def _prefill(
    ctx: CommandContext, receipt: ReceiptRow, source: dict[uuid.UUID, ReceiptLineRow]
) -> list[dict[str, Any]]:
    done = returned_qty(ctx, list(source), None)
    out = []
    for src in source.values():
        left = Decimal(src.stock_qty) - done.get(src.id, Decimal(0))
        if left > 0:
            out.append({"receipt_line_id": str(src.id), "qty": format_qty(left)})
    if not out:
        raise Problem(409, "nothing_to_return", "這張進貨單已經全部退出，沒有可以退的數量")
    return out


def _source(ctx: CommandContext, receipt: ReceiptRow) -> dict[uuid.UUID, ReceiptLineRow]:
    return {r.id: r for r in dl.lines_of(ctx, ReceiptLineRow, receipt)}


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, CREATE_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    kind = body.get("source_kind")
    if kind not in (None, "") and kind != receipts.KIND:
        raise dl.payload_invalid("進貨退出單只能由進貨單轉入")
    receipt_id = body.get("receipt_id")
    source_id = body.get("source_id") if kind not in (None, "") else None
    if receipt_id in (None, ""):
        receipt_id = source_id
    elif source_id not in (None, "") and str(source_id) != str(receipt_id):
        raise dl.payload_invalid("來源單據與進貨單不一致")
    receipt = _receipt(ctx, receipt_id)
    source = _source(ctx, receipt)
    raw = dl.raw_lines(body, required=False) or _prefill(ctx, receipt, source)
    rows = _lines(ctx, raw, source)
    _check_limits(ctx, source, rows, None)
    doc = docs.new_doc(
        ctx,
        ReturnRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        supplier_id=receipt.supplier_id,
        receipt_id=receipt.id,
        price_includes_tax=receipt.price_includes_tax,
        source_kind=receipts.KIND,
        source_id=receipt.id,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, ReturnLineRow, doc, rows)
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, HEADER_KEYS)
    doc = docs.load(ctx, ReturnRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "lines" in body:
        receipt = docs.load(ctx, ReceiptRow, doc.receipt_id)
        source = _source(ctx, receipt)
        rows = _lines(ctx, dl.raw_lines(body), source)
        _check_limits(ctx, source, rows, doc.id)
        docs.replace_lines(ctx, ReturnLineRow, doc, rows)
    docs.touch(ctx, doc)
    return str(doc.id)


def _amounts(rows: list[ReturnLineRow], source: dict[uuid.UUID, ReceiptLineRow]) -> list[int]:
    """各列未稅分（正數）：原列未稅分 × 退出庫存數量 ÷ 原列庫存數量。"""
    out = []
    for r in rows:
        src = source[r.receipt_line_id]
        net = Decimal(src.net_minor or 0)
        out.append(round_half_up(net * Decimal(r.stock_qty) / Decimal(src.stock_qty)))
    return out


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, ReturnRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    receipt = _receipt(ctx, doc.receipt_id)
    source = _source(ctx, receipt)
    rows = dl.lines_of(ctx, ReturnLineRow, doc)
    _check_limits(ctx, source, rows, doc.id)
    cents = _amounts(rows, source)
    moves: list[ledger.MoveIn] = []
    items: dict[uuid.UUID, ItemRow] = {}
    for row, amount in zip(rows, cents, strict=True):
        item = items.setdefault(row.item_id, dl.any_item(ctx, row.item_id))
        if not lines.stocked(item):
            continue
        assert row.warehouse_id is not None
        moves.append(
            ledger.MoveIn(
                item_id=item.id,
                warehouse_id=row.warehouse_id,
                qty=-row.stock_qty,
                move_kind="purchase_return",
                doc_kind=KIND,
                doc_id=doc.id,
                doc_line_id=row.id,
                doc_date=doc.doc_date,
                lot_id=row.lot_id if item.lot_tracked else None,
                inflow_value_minor=-amount,
            )
        )
    ledger.post_moves(ctx, moves)
    tax_types = [r.tax_type for r in rows]
    groups = lines.groups_from_net_cents(cents, tax_types)
    dollars = lines.line_net_dollars(groups, cents, tax_types)
    payload = lines.event_payload(
        ctx,
        doc,
        groups,
        [
            lines.EventLine(r.item_id, items[r.item_id].item_type, Decimal(r.stock_qty), d)
            for r, d in zip(rows, dollars, strict=True)
        ],
        invoice_no=receipt.supplier_invoice_no,
        invoice_date=receipt.supplier_invoice_date,
    )
    payload["receipt_id"] = str(receipt.id)
    events.emit(ctx, EVENT_TYPE, dl.doc_ref(doc), payload, occurred_on=doc.doc_date)
    docs.mark_posted(ctx, doc)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, ReturnRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        date_guard.check(ctx, doc.doc_date, KIND)
        ledger.reverse_moves(ctx, KIND, doc.id)
        lines.emit_reversal(ctx, doc, EVENT_TYPE)
    docs.mark_voided(ctx, doc, reason)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------


def out(ctx: CommandContext, doc: ReturnRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, ReturnLineRow, doc)
    receipt = docs.load(ctx, ReceiptRow, doc.receipt_id)
    source = _source(ctx, receipt)
    done = returned_qty(ctx, list(source), doc.id)
    look = lines.Lookup(ctx, rows)
    cents = _amounts(rows, source)
    out_lines = []
    for r, amount in zip(rows, cents, strict=True):
        line = lines.line_out(look, r)
        src = source[r.receipt_line_id]
        line["receipt_line_id"] = str(r.receipt_line_id)
        line["received_qty"] = format_qty(Decimal(src.stock_qty))
        line["returned_qty"] = format_qty(done.get(src.id, Decimal(0)))
        line["net_minor"] = amount
        out_lines.append(line)
    data = docs.header_out(
        doc,
        lines=out_lines,
        flow=[
            {
                "kind": receipts.KIND,
                "id": str(receipt.id),
                "doc_no": receipt.doc_no,
                "label": "進貨單",
                "state": "done",
                "progress": None,
            },
            {
                "kind": KIND,
                "id": str(doc.id),
                "doc_no": doc.doc_no,
                "label": "進貨退出單",
                "state": "done" if doc.status == docs.POSTED else "pending",
                "progress": None,
            },
        ],
        void=dl.void_state(doc),
        next_action=dl.next_post(doc, "過帳"),
    )
    data.update(lines.header_fields(ctx, doc, lines.party_names(ctx, {doc.supplier_id})))
    data["receipt_id"] = str(receipt.id)
    data["receipt_no"] = receipt.doc_no
    groups = lines.groups_from_net_cents(cents, [r.tax_type for r in rows])
    data.update(lines.totals_out(groups))
    return data


def summary(ctx: CommandContext, doc: ReturnRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, ReturnLineRow, doc)
    receipt = docs.load(ctx, ReceiptRow, doc.receipt_id)
    groups = lines.groups_from_net_cents(
        _amounts(rows, _source(ctx, receipt)), [r.tax_type for r in rows]
    )
    return lines.summary(ctx, doc, lines.totals_out(groups)["total"])
