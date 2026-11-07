"""採購單（`PO`／`pur_order`，子專案 2 §5.5）。

- 狀態 `draft → confirmed → partially_received → received → closed`，另有 `voided`；
- 表頭與明細的共同欄位見 `purchasing.lines`；明細的倉庫可以留空（公司有多個倉庫、明細與表頭
  都沒填時），到進貨時再決定；明細另有 `expected_date`（預計到貨日）與
  `received_qty`（已進貨的**庫存數量**，由進貨單過帳與作廢維護）；
- 確認（`po.confirm`）後不能修改；結案（`po.close`）把未進貨的數量關掉；
- 作廢：沒有進貨時只改狀態（採購單不寫庫存異動）；已有進貨 409 `doc_has_downstream`，
  替代做法 `{kind: null, verb: "close", label: "結案"}`（已結案的不再提供替代做法）。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.purchasing import lines
from src.modules.erp.purchasing.entity import OrderLineRow, OrderRow, ReceiptRow
from src.platform import audit
from src.platform.context import CommandContext

KIND = "pur_order"
PREFIX = "po"
CONFIRMED = "confirmed"
PARTIAL = "partially_received"
RECEIVED = "received"
CLOSED = "closed"
OPEN = (CONFIRMED, PARTIAL, RECEIVED)
BODY_KEYS = {
    "doc_date",
    "notes",
    "supplier_id",
    "price_includes_tax",
    "order_discount",
    "warehouse_id",
    "lines",
}
LINE_KEYS = lines.LINE_KEYS | {"expected_date"}

docs.register_doc_table(
    KIND,
    OrderRow,
    code="PO",
    label="採購單",
    action_prefix=PREFIX,
    status_labels={
        CONFIRMED: "已確認",
        PARTIAL: "部分進貨",
        RECEIVED: "已進貨",
        CLOSED: "已結案",
    },
)
audit.register_table(
    KIND,
    (
        "doc_date",
        "status",
        "notes",
        "supplier_id",
        "price_includes_tax",
        "order_discount",
        "warehouse_id",
        "void_reason",
    ),
)
audit.register_table(
    "pur_order_line",
    ("item_id", "qty", "unit", "unit_price_minor", "discount_pct", "tax_type", "received_qty"),
)


def _house_of(ctx: CommandContext, doc: OrderRow) -> Any:
    return dl.warehouse(ctx, doc.warehouse_id) if doc.warehouse_id is not None else None


def _lines(ctx: CommandContext, body: dict[str, Any], header: Any) -> list[OrderLineRow]:
    out: list[OrderLineRow] = []
    for raw in dl.raw_lines(body):
        dl.only_keys(raw, LINE_KEYS)
        parsed = lines.parse_line(
            ctx,
            raw,
            header,
            default_price=lines.last_price,
            lot_mode="none",
            warehouse_required=False,
        )
        out.append(
            OrderLineRow(
                workspace_id=parsed.item.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                expected_date=dl.optional_date(raw.get("expected_date"), "預計到貨日"),
                **parsed.fields,
            )
        )
    return out


def create(
    ctx: CommandContext,
    body: dict[str, Any],
    *,
    source_kind: str | None = None,
    source_id: uuid.UUID | None = None,
) -> str:
    """`po.create`；`source_kind`／`source_id` 只由程式內部的轉單帶入（例如物料需求規劃）。"""
    dl.only_keys(body, BODY_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    party, profile = lines.supplier(ctx, body.get("supplier_id"))
    house = lines.header_warehouse(ctx, body.get("warehouse_id"), profile)
    rows = _lines(ctx, body, house)
    doc = docs.new_doc(
        ctx,
        OrderRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        source_kind=source_kind,
        source_id=source_id,
        supplier_id=party.id,
        price_includes_tax=lines.price_includes_tax(body, profile),
        order_discount=lines.order_discount(body.get("order_discount")),
        warehouse_id=house.id if house is not None else None,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, OrderLineRow, doc, rows)
    lines.totals(doc, rows)  # 折扣不合法時 422
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, BODY_KEYS)
    doc = docs.load(ctx, OrderRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    profile = None
    if "supplier_id" in body:
        party, profile = lines.supplier(ctx, body.get("supplier_id"))
        doc.supplier_id = party.id
    if "price_includes_tax" in body:
        doc.price_includes_tax = lines.price_includes_tax(body, profile)
    if "order_discount" in body:
        doc.order_discount = lines.order_discount(body.get("order_discount"))
    if "warehouse_id" in body:
        house = lines.header_warehouse(ctx, body.get("warehouse_id"), None)
        doc.warehouse_id = house.id if house is not None else None
    if "lines" in body:
        docs.replace_lines(ctx, OrderLineRow, doc, _lines(ctx, body, _house_of(ctx, doc)))
    lines.totals(doc, dl.lines_of(ctx, OrderLineRow, doc))
    docs.touch(ctx, doc)
    return str(doc.id)


def confirm(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, OrderRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="確認")
    docs.mark_posted(ctx, doc, CONFIRMED)
    return str(doc.id)


def close(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, OrderRow, doc_id, expect_version=version)
    docs.require_status(doc, *OPEN, verb="結案")
    doc.status = CLOSED
    docs.touch(ctx, doc)
    return str(doc.id)


def _has_receipts(ctx: CommandContext, doc: OrderRow) -> bool:
    stmt = (
        select(ReceiptRow.id)
        .where(ReceiptRow.workspace_id == doc.workspace_id)
        .where(ReceiptRow.source_kind == KIND, ReceiptRow.source_id == doc.id)
        .where(ReceiptRow.status == docs.POSTED)
        .limit(1)
    )
    return ctx.db.execute(stmt).first() is not None


def _blockers(ctx: CommandContext, doc: OrderRow) -> list[docs.VoidBlocker]:
    if doc.status == docs.DRAFT or not _has_receipts(ctx, doc):
        return []
    if doc.status == CLOSED:
        return [docs.VoidBlocker("這張採購單已經有進貨，不能作廢")]
    return [
        docs.VoidBlocker(
            "這張採購單已經有進貨，不能作廢；不再進貨的話請改為結案",
            alternative_kind=None,
            alternative_label="結案",
            alternative_verb="close",
        )
    ]


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, OrderRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, *OPEN, CLOSED, verb="作廢")
    docs.ensure_voidable(_blockers(ctx, doc))
    docs.mark_voided(ctx, doc, reason)
    return str(doc.id)


# --- 進貨單維護已進數量與狀態 -------------------------------------------------------------


def add_received(ctx: CommandContext, doc: OrderRow, deltas: dict[uuid.UUID, Decimal]) -> None:
    """進貨單過帳（正數）或作廢（負數）時調整明細的已進數量，再依已進數量更新狀態
    （草稿、已結案、已作廢的狀態不變）。"""
    rows = dl.lines_of(ctx, OrderLineRow, doc)
    for r in rows:
        if r.id in deltas:
            r.received_qty = Decimal(r.received_qty) + deltas[r.id]
            ctx.db.add(r)
    if doc.status in OPEN:
        if rows and all(Decimal(r.received_qty) >= Decimal(r.stock_qty) for r in rows):
            doc.status = RECEIVED
        elif any(Decimal(r.received_qty) > 0 for r in rows):
            doc.status = PARTIAL
        else:
            doc.status = CONFIRMED
    docs.touch(ctx, doc)


# --- 輸出 -------------------------------------------------------------------------------


def _flow(ctx: CommandContext, doc: OrderRow, rows: list[OrderLineRow]) -> list[dict[str, Any]]:
    ordered = sum((Decimal(r.stock_qty) for r in rows), Decimal(0))
    got = sum((Decimal(r.received_qty) for r in rows), Decimal(0))
    receipts = ctx.db.execute(
        select(ReceiptRow)
        .where(ReceiptRow.workspace_id == doc.workspace_id)
        .where(ReceiptRow.source_kind == KIND, ReceiptRow.source_id == doc.id)
        .where(ReceiptRow.status != docs.VOIDED)
        .order_by(ReceiptRow.seq)  # type: ignore[arg-type]
    ).scalars()
    flow: list[dict[str, Any]] = [
        {
            "kind": KIND,
            "id": str(doc.id),
            "doc_no": doc.doc_no,
            "label": "採購單",
            "state": "pending" if doc.status == docs.DRAFT else "done",
            "progress": None,
        }
    ]
    steps = [
        {
            "kind": "pur_receipt",
            "id": str(r.id),
            "doc_no": r.doc_no,
            "label": "進貨單",
            "state": "done" if r.status == docs.POSTED else "pending",
            "progress": None,
        }
        for r in receipts
    ]
    if not steps:
        state = "pending"
        steps = [{"kind": "pur_receipt", "id": None, "doc_no": None, "label": "進貨"}]
    else:
        state = "done" if got >= ordered else "partial"
    for step in steps:
        step.setdefault("state", state)
        step.setdefault("progress", f"已收 {format_qty(got)}／{format_qty(ordered)}")
    return flow + steps


def out(ctx: CommandContext, doc: OrderRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, OrderLineRow, doc)
    look = lines.Lookup(ctx, rows, doc.warehouse_id)
    result, _net = lines.totals(doc, rows)
    out_lines = []
    for r in rows:
        line = lines.line_out(look, r)
        line["expected_date"] = r.expected_date.isoformat() if r.expected_date else None
        line["received_qty"] = format_qty(Decimal(r.received_qty))
        out_lines.append(line)
    voidable = doc.status != docs.VOIDED
    data = docs.header_out(
        doc,
        lines=out_lines,
        flow=_flow(ctx, doc, rows),
        void=docs.void_out(_blockers(ctx, doc) if voidable else [], allowed_status=voidable),
        next_action=(
            {"verb": "confirm", "label": "確認採購單"} if doc.status == docs.DRAFT else None
        ),
    )
    data.update(lines.header_fields(ctx, doc, lines.party_names(ctx, {doc.supplier_id})))
    data["order_discount"] = doc.order_discount
    data["warehouse_id"] = str(doc.warehouse_id) if doc.warehouse_id else None
    data["warehouse_name"] = look.house_name(doc.warehouse_id)
    data["secondary_actions"] = [{"verb": "close", "label": "結案"}] if doc.status in OPEN else []
    data.update(lines.totals_out(result.groups))
    return data


def summary(ctx: CommandContext, doc: OrderRow) -> dict[str, Any]:
    result, _net = lines.totals(doc, dl.lines_of(ctx, OrderLineRow, doc))
    return lines.summary(ctx, doc, str(result.total))
