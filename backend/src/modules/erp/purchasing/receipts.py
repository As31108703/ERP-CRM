"""進貨單（`GR`／`pur_receipt`，子專案 2 §5.5）。

- 狀態 `draft → posted`，另有 `voided`；表頭與明細的共同欄位見 `purchasing.lines`；
- 轉進貨：`{source_kind: "pur_order", source_id}`，採購單必須已確認（含部分進貨、已進貨）；
  沒有給明細時帶入「採購 − 已進」的數量（整箱時沿用採購單位，否則換成庫存單位），
  單價、稅別、折扣、倉庫沿用採購單明細（採購單明細沒有倉庫時依進貨單表頭 → 公司唯一的倉庫，
  都沒有 422 `warehouse_required`）；全部進完時 409 `nothing_to_receive`。
  明細的 `source_line_id` 必須是來源採購單的明細；超過採購量時單據輸出帶
  `warnings: [{code: "over_receipt", label}]`，仍可過帳；
- 批號商品：草稿可以先不填批號，過帳時必須有（422 `lot_required`），新批號以 `resolve_lot` 建立；
- 過帳：每個庫存商品明細寫一筆 `receipt` 異動，`inflow_value_minor` 是該列未稅金額
  （`net_cents_by_line`，總和 = 未稅元 × 100）；勞務明細（例如運費）不寫異動、不分攤進存貨成本；
  更新商品的最近進價 `purchase_price_minor = round_half_up(該列未稅分 ÷ 庫存數量)`（單價 0 的列
  不更新）、採購單的
  已進數量與狀態，並寫一筆 `purchasing.receipt_posted`；
- 作廢：草稿只改狀態；已過帳的寫反向異動（庫存會變負數時 409 `stock_insufficient`）、扣回採購單
  已進數量、寫反向事件；有已過帳的進貨退出單時 409 `doc_has_downstream`，替代做法
  `{kind: "pur_return", verb: null, label: "開進貨退出單"}`；
- 補填供應商發票 `receipt.set_supplier_invoice {invoice_no, invoice_date}`：發票號碼 NFKC、去空白、
  轉大寫後必須是 `[A-Z]{2}\\d{8}`（否則 422 `invoice_no_invalid`）；不改庫存；已過帳時寫
  `purchasing.supplier_invoice_set`（草稿只記下，過帳事件會帶上）。
"""

import re
import unicodedata
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.core.twd import round_half_up
from src.modules.erp import date_guard
from src.modules.erp.common import docs, notices, routes
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import availability, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.purchasing import lines, orders
from src.modules.erp.purchasing.entity import (
    OrderLineRow,
    OrderRow,
    ReceiptLineRow,
    ReceiptRow,
    ReturnRow,
)
from src.platform import audit, events
from src.platform.context import CommandContext
from src.platform.records import parse_id

KIND = "pur_receipt"
PREFIX = "receipt"
EVENT_TYPE = "purchasing.receipt_posted"
INVOICE_EVENT = "purchasing.supplier_invoice_set"
HEADER_KEYS = {
    "doc_date",
    "notes",
    "supplier_id",
    "price_includes_tax",
    "order_discount",
    "warehouse_id",
    "lines",
}
CREATE_KEYS = HEADER_KEYS | {"source_kind", "source_id"}
INVOICE_KEYS = {"invoice_no", "invoice_date"}
_INVOICE_RE = re.compile(r"[A-Z]{2}[0-9]{8}", re.ASCII)
# 沒填時沿用來源採購單明細的欄位
_FROM_SOURCE = ("tax_type", "discount_pct", "description", "warehouse_id")

docs.register_doc_table(KIND, ReceiptRow, code="GR", label="進貨單", action_prefix=PREFIX)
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
        "supplier_invoice_no",
        "supplier_invoice_date",
        "void_reason",
    ),
)
audit.register_table(
    "pur_receipt_line",
    ("item_id", "qty", "unit", "unit_price_minor", "discount_pct", "tax_type", "lot_no"),
)


# --- 來源採購單 ---------------------------------------------------------------------------


def _source_lines(ctx: CommandContext, order: OrderRow | None) -> dict[uuid.UUID, OrderLineRow]:
    if order is None:
        return {}
    return {r.id: r for r in dl.lines_of(ctx, OrderLineRow, order)}


def _converted_price(src: OrderLineRow, item: ItemRow, unit: str) -> int:
    """來源明細的單價換算成這一列的輸入單位。"""
    if src.unit == unit:
        return src.unit_price_minor
    if unit == "stock":
        return round_half_up(Decimal(src.unit_price_minor) / item.purchase_factor)
    return src.unit_price_minor * item.purchase_factor


def _lines(
    ctx: CommandContext,
    raw_lines: list[dict[str, Any]],
    header: Any,
    source: dict[uuid.UUID, OrderLineRow] | None,
) -> list[ReceiptLineRow]:
    out: list[ReceiptLineRow] = []
    for raw in raw_lines:
        dl.only_keys(raw, lines.LINE_KEYS)
        src: OrderLineRow | None = None
        if raw.get("source_line_id") not in (None, ""):
            if source is None:
                raise dl.payload_invalid("沒有來源採購單的進貨單不能指定來源明細")
            line_id = parse_id(raw.get("source_line_id"))
            src = source.get(line_id) if line_id is not None else None
            if src is None or str(src.item_id) != str(raw.get("item_id")):
                raise dl.payload_invalid("來源明細不是這張採購單同一項商品的明細")
            raw = dict(raw)
            for key in _FROM_SOURCE:
                if raw.get(key) in (None, "") and getattr(src, key) is not None:
                    raw[key] = str(getattr(src, key))

        def price_default(item: ItemRow, unit: str, src: OrderLineRow | None = src) -> int:
            return _converted_price(src, item, unit) if src else lines.last_price(item, unit)

        parsed = lines.parse_line(ctx, raw, header, default_price=price_default, lot_mode="inbound")
        out.append(
            ReceiptLineRow(
                workspace_id=parsed.item.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                source_line_id=src.id if src else None,
                **parsed.fields,
            )
        )
    return out


def _prefill(ctx: CommandContext, order: OrderRow) -> list[dict[str, Any]]:
    """「採購 − 已進」的明細；整箱時沿用採購單位，否則換成庫存單位。"""
    out: list[dict[str, Any]] = []
    for src in dl.lines_of(ctx, OrderLineRow, order):
        left = Decimal(src.stock_qty) - Decimal(src.received_qty)
        if left <= 0:
            continue
        item = dl.any_item(ctx, src.item_id)
        unit = src.unit
        qty = left
        if unit == "purchase":
            boxes = left / item.purchase_factor
            if boxes == boxes.to_integral_value():
                qty = boxes
            else:
                unit = "stock"
        out.append(
            {
                "item_id": str(src.item_id),
                "qty": format_qty(qty),
                "unit": unit,
                "unit_price_minor": _converted_price(src, item, unit),
                "source_line_id": str(src.id),
            }
        )
    if not out:
        raise Problem(409, "nothing_to_receive", "這張採購單已經全部進貨，沒有可以帶入的數量")
    return out


def _order(ctx: CommandContext, doc: ReceiptRow) -> OrderRow | None:
    if doc.source_id is None:
        return None
    return docs.load(ctx, OrderRow, doc.source_id)


# --- 命令 -------------------------------------------------------------------------------


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, CREATE_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    order: OrderRow | None = None
    kind = body.get("source_kind")
    if kind not in (None, ""):
        if kind != orders.KIND:
            raise dl.payload_invalid("進貨單只能由採購單轉入")
        order = docs.load(ctx, OrderRow, body.get("source_id"))
        docs.require_status(order, *orders.OPEN, verb="轉進貨")
        given = body.get("supplier_id")
        if given not in (None, "") and str(given) != str(order.supplier_id):
            raise dl.payload_invalid("進貨單的供應商必須與採購單相同")
        party, profile = lines.supplier(ctx, order.supplier_id, active=False)
    else:
        party, profile = lines.supplier(ctx, body.get("supplier_id"))
    house_value = body.get("warehouse_id")
    if house_value in (None, "") and order is not None and order.warehouse_id is not None:
        house_value = str(order.warehouse_id)
    house = lines.header_warehouse(ctx, house_value, profile)
    if "price_includes_tax" in body and body["price_includes_tax"] is not None:
        includes = lines.price_includes_tax(body, profile)
    elif order is not None:
        includes = order.price_includes_tax
    else:
        includes = lines.price_includes_tax(body, profile)
    raw = dl.raw_lines(body, required=order is None) or (
        _prefill(ctx, order) if order is not None else []
    )
    rows = _lines(ctx, raw, house, _source_lines(ctx, order) if order else None)
    doc = docs.new_doc(
        ctx,
        ReceiptRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        supplier_id=party.id,
        price_includes_tax=includes,
        order_discount=lines.order_discount(body.get("order_discount")),
        warehouse_id=house.id if house is not None else None,
        source_kind=orders.KIND if order else None,
        source_id=order.id if order else None,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, ReceiptLineRow, doc, rows)
    lines.totals(doc, rows)
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, HEADER_KEYS)
    doc = docs.load(ctx, ReceiptRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    profile = None
    if "supplier_id" in body and str(body.get("supplier_id")) != str(doc.supplier_id):
        if doc.source_id is not None:
            raise dl.payload_invalid("進貨單的供應商必須與採購單相同")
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
        header = dl.warehouse(ctx, doc.warehouse_id) if doc.warehouse_id else None
        order = _order(ctx, doc)
        source = _source_lines(ctx, order) if order else None
        rows = _lines(ctx, dl.raw_lines(body), header, source)
        docs.replace_lines(ctx, ReceiptLineRow, doc, rows)
    lines.totals(doc, dl.lines_of(ctx, ReceiptLineRow, doc))
    docs.touch(ctx, doc)
    return str(doc.id)


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, ReceiptRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    order = _order(ctx, doc)
    if order is not None:
        docs.require_status(order, *orders.OPEN, orders.CLOSED, verb="進貨")
    rows = dl.lines_of(ctx, ReceiptLineRow, doc)
    result, net = lines.totals(doc, rows)
    moves: list[ledger.MoveIn] = []
    items: dict[uuid.UUID, ItemRow] = {}
    received: dict[uuid.UUID, Decimal] = {}
    for row, cents in zip(rows, net, strict=True):
        item = items.setdefault(row.item_id, dl.any_item(ctx, row.item_id))
        row.net_minor = cents
        # 單價 0（贈品）不覆蓋最近進價
        if row.unit_price_minor > 0:
            item.purchase_price_minor = lines.unit_cost(cents, row.stock_qty)
            ctx.db.add(item)
        if row.source_line_id is not None:
            received[row.source_line_id] = (
                received.get(row.source_line_id, Decimal(0)) + row.stock_qty
            )
        if lines.stocked(item):
            assert row.warehouse_id is not None
            dl.warehouse(ctx, row.warehouse_id)
            lot_id = None
            if item.lot_tracked:
                lot_id = row.lot_id or lots.resolve_lot(
                    ctx, item, row.lot_no, row.expiry_date, doc.doc_date
                )
            row.lot_id = lot_id
            moves.append(
                ledger.MoveIn(
                    item_id=item.id,
                    warehouse_id=row.warehouse_id,
                    qty=row.stock_qty,
                    move_kind="receipt",
                    doc_kind=KIND,
                    doc_id=doc.id,
                    doc_line_id=row.id,
                    doc_date=doc.doc_date,
                    lot_id=lot_id,
                    inflow_value_minor=cents,
                )
            )
        ctx.db.add(row)
    ledger.post_moves(ctx, moves)
    if order is not None and received:
        orders.add_received(ctx, order, received)
    tax_types = [r.tax_type for r in rows]
    dollars = lines.line_net_dollars(result.groups, net, tax_types)  # type: ignore[arg-type]
    payload = lines.event_payload(
        ctx,
        doc,
        result.groups,  # type: ignore[arg-type]
        [
            lines.EventLine(r.item_id, items[r.item_id].item_type, Decimal(r.stock_qty), d)
            for r, d in zip(rows, dollars, strict=True)
        ],
        invoice_no=doc.supplier_invoice_no,
        invoice_date=doc.supplier_invoice_date,
    )
    events.emit(ctx, EVENT_TYPE, dl.doc_ref(doc), payload, occurred_on=doc.doc_date)
    docs.mark_posted(ctx, doc)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def _has_returns(ctx: CommandContext, doc: ReceiptRow) -> bool:
    stmt = (
        select(ReturnRow.id)
        .where(ReturnRow.workspace_id == doc.workspace_id, ReturnRow.receipt_id == doc.id)
        .where(ReturnRow.status == docs.POSTED)
        .limit(1)
    )
    return ctx.db.execute(stmt).first() is not None


def _blockers(ctx: CommandContext, doc: ReceiptRow) -> list[docs.VoidBlocker]:
    if doc.status != docs.POSTED or not _has_returns(ctx, doc):
        return []
    return [
        docs.VoidBlocker(
            "這張進貨單已經有進貨退出單，不能作廢；要退貨請開進貨退出單",
            alternative_kind="pur_return",
            alternative_label="開進貨退出單",
            alternative_verb=None,
        )
    ]


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, ReceiptRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        docs.ensure_voidable(_blockers(ctx, doc))
        date_guard.check(ctx, doc.doc_date, KIND)
        ledger.reverse_moves(ctx, KIND, doc.id)
        order = _order(ctx, doc)
        if order is not None:
            back: dict[uuid.UUID, Decimal] = {}
            for r in dl.lines_of(ctx, ReceiptLineRow, doc):
                if r.source_line_id is not None:
                    back[r.source_line_id] = back.get(r.source_line_id, Decimal(0)) - r.stock_qty
            if back:
                orders.add_received(ctx, order, back)
        lines.emit_reversal(ctx, doc, EVENT_TYPE)
        docs.mark_voided(ctx, doc, reason)
        availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    else:
        docs.mark_voided(ctx, doc, reason)
    return str(doc.id)


def invoice_no(value: object) -> str:
    text = unicodedata.normalize("NFKC", value).strip().upper() if isinstance(value, str) else ""
    if _INVOICE_RE.fullmatch(text) is None:
        raise Problem(
            422, "invoice_no_invalid", "發票號碼是 2 個大寫英文字母加 8 位數字，例如 AB12345678"
        )
    return text


def set_supplier_invoice(
    ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int
) -> str:
    dl.only_keys(body, INVOICE_KEYS)
    number = invoice_no(body.get("invoice_no"))
    day = routes.parse_date(body.get("invoice_date"), "date_invalid", "發票日期格式不正確")
    doc = docs.load(ctx, ReceiptRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="補填供應商發票")
    doc.supplier_invoice_no = number
    doc.supplier_invoice_date = day
    docs.touch(ctx, doc)
    if doc.status == docs.POSTED:
        events.emit(
            ctx,
            INVOICE_EVENT,
            dl.doc_ref(doc),
            {
                "schema": 1,
                "receipt_id": str(doc.id),
                "invoice_no": number,
                "invoice_date": day.isoformat(),
            },
            occurred_on=doc.doc_date,
        )
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------


def _warnings(
    ctx: CommandContext, doc: ReceiptRow, rows: list[ReceiptLineRow]
) -> list[dict[str, Any]]:
    """超過採購量：草稿以「已進 + 這張」比較，已過帳的已進數量已含這張。"""
    order = _order(ctx, doc)
    if order is None or doc.status == docs.VOIDED:
        return []
    source = _source_lines(ctx, order)
    mine: dict[uuid.UUID, Decimal] = {}
    for r in rows:
        if r.source_line_id is not None:
            mine[r.source_line_id] = mine.get(r.source_line_id, Decimal(0)) + r.stock_qty
    for line_id, qty in mine.items():
        src = source.get(line_id)
        if src is None:
            continue
        got = Decimal(src.received_qty) + (qty if doc.status == docs.DRAFT else 0)
        if got > Decimal(src.stock_qty):
            return [notices.warning(notices.OVER_RECEIPT)]
    return []


def _flow(ctx: CommandContext, doc: ReceiptRow) -> list[dict[str, Any]]:
    flow: list[dict[str, Any]] = []
    order = _order(ctx, doc)
    if order is not None:
        flow.append(
            {
                "kind": orders.KIND,
                "id": str(order.id),
                "doc_no": order.doc_no,
                "label": "採購單",
                "state": "done",
                "progress": None,
            }
        )
    flow.append(
        {
            "kind": KIND,
            "id": str(doc.id),
            "doc_no": doc.doc_no,
            "label": "進貨單",
            "state": "done" if doc.status == docs.POSTED else "pending",
            "progress": None,
        }
    )
    returns = ctx.db.execute(
        select(ReturnRow)
        .where(ReturnRow.workspace_id == doc.workspace_id, ReturnRow.receipt_id == doc.id)
        .where(ReturnRow.status != docs.VOIDED)
        .order_by(ReturnRow.seq)  # type: ignore[arg-type]
    ).scalars()
    for r in returns:
        flow.append(
            {
                "kind": "pur_return",
                "id": str(r.id),
                "doc_no": r.doc_no,
                "label": "進貨退出單",
                "state": "done" if r.status == docs.POSTED else "pending",
                "progress": None,
            }
        )
    return flow


def out(ctx: CommandContext, doc: ReceiptRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, ReceiptLineRow, doc)
    look = lines.Lookup(ctx, rows, doc.warehouse_id)
    result, _net = lines.totals(doc, rows)
    out_lines = []
    for r in rows:
        line = lines.line_out(look, r)
        line["net_minor"] = r.net_minor
        out_lines.append(line)
    voidable = doc.status in (docs.DRAFT, docs.POSTED)
    data = docs.header_out(
        doc,
        lines=out_lines,
        flow=_flow(ctx, doc),
        void=docs.void_out(_blockers(ctx, doc), allowed_status=voidable),
        next_action=dl.next_post(doc, "過帳"),
    )
    data.update(lines.header_fields(ctx, doc, lines.party_names(ctx, {doc.supplier_id})))
    data["order_discount"] = doc.order_discount
    data["warehouse_id"] = str(doc.warehouse_id) if doc.warehouse_id else None
    data["warehouse_name"] = look.house_name(doc.warehouse_id)
    data["supplier_invoice_no"] = doc.supplier_invoice_no
    data["supplier_invoice_date"] = (
        doc.supplier_invoice_date.isoformat() if doc.supplier_invoice_date else None
    )
    data["warnings"] = _warnings(ctx, doc, rows)
    data.update(lines.totals_out(result.groups))  # type: ignore[arg-type]
    return data


def summary(ctx: CommandContext, doc: ReceiptRow) -> dict[str, Any]:
    result, _net = lines.totals(doc, dl.lines_of(ctx, ReceiptLineRow, doc))
    return lines.summary(ctx, doc, str(result.total))
