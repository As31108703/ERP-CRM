"""調撥單（`TR`／`inv_transfer`，子專案 2 §5.4）：一次完成出庫與入庫。

- 表頭 `from_warehouse_id`、`to_warehouse_id`（相同 422 `payload_invalid`）；
- 明細 `{item_id, qty, lot_id? | lot_no?, warehouse_id?}`：批號商品可指定批號（`lot_no` 必須是既有
  批號，否則 404 `lot_missing`），沒有指定時過帳依先到期先出自動選（出庫與入庫的批號相同）；
  明細的 `warehouse_id` 不使用（調出、調入倉一律以表頭為準）；
- 過帳寫 `transfer_out`（出庫倉，負數）與 `transfer_in`（入庫倉，正數），出庫倉不足 409
  `stock_insufficient`；作廢：草稿直接作廢，已過帳的寫反向異動（入庫倉已不足時同樣 409）。
"""

import uuid
from typing import Any

from src.modules.erp import date_guard
from src.modules.erp.common import docs
from src.modules.erp.inventory import availability, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.ledger_entity import TransferLineRow, TransferRow
from src.platform import audit
from src.platform.context import CommandContext

KIND = "inv_transfer"
PREFIX = "transfer"
BODY_KEYS = {"doc_date", "notes", "from_warehouse_id", "to_warehouse_id", "lines"}
LINE_KEYS = {"item_id", "qty", "lot_id", "lot_no", "warehouse_id"}

docs.register_doc_table(KIND, TransferRow, code="TR", label="調撥單", action_prefix=PREFIX)
audit.register_table(
    KIND, ("doc_date", "status", "notes", "from_warehouse_id", "to_warehouse_id", "void_reason")
)


def _houses(ctx: CommandContext, body: dict[str, Any]) -> tuple[uuid.UUID, uuid.UUID]:
    src = dl.warehouse(ctx, body.get("from_warehouse_id"))
    dst = dl.warehouse(ctx, body.get("to_warehouse_id"))
    if src.id == dst.id:
        raise dl.payload_invalid("調出與調入不能是同一個倉庫")
    return src.id, dst.id


def _lines(ctx: CommandContext, body: dict[str, Any]) -> list[TransferLineRow]:
    out: list[TransferLineRow] = []
    for raw in dl.raw_lines(body):
        dl.only_keys(raw, LINE_KEYS)
        item = dl.stocked_item(ctx, raw.get("item_id"))
        q = dl.qty(raw.get("qty"), item)
        lot_id = lots.outbound_lot(ctx, item, raw)
        out.append(
            TransferLineRow(
                workspace_id=item.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                item_id=item.id,
                qty=q,
                lot_id=lot_id,
            )
        )
    return out


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, BODY_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    src, dst = _houses(ctx, body)
    doc = docs.new_doc(
        ctx,
        TransferRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        from_warehouse_id=src,
        to_warehouse_id=dst,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, TransferLineRow, doc, _lines(ctx, body))
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, BODY_KEYS)
    doc = docs.load(ctx, TransferRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "from_warehouse_id" in body or "to_warehouse_id" in body:
        merged = {
            "from_warehouse_id": body.get("from_warehouse_id", str(doc.from_warehouse_id)),
            "to_warehouse_id": body.get("to_warehouse_id", str(doc.to_warehouse_id)),
        }
        doc.from_warehouse_id, doc.to_warehouse_id = _houses(ctx, merged)
    if "lines" in body:
        docs.replace_lines(ctx, TransferLineRow, doc, _lines(ctx, body))
    docs.touch(ctx, doc)
    return str(doc.id)


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, TransferRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    dl.warehouse(ctx, doc.from_warehouse_id)
    dl.warehouse(ctx, doc.to_warehouse_id)
    company = ctx.require_workspace()
    # 逐列寫入：同一商品出現在多列時，後面的列以前面列扣過之後的餘額選批號
    for line in dl.lines_of(ctx, TransferLineRow, doc):
        item = dl.stocked_item(ctx, line.item_id)
        if line.lot_id is not None or not item.lot_tracked:
            picks = [(line.lot_id, line.qty)]
        else:
            picks = lots.pick_fefo(ctx.db, company.id, item.id, doc.from_warehouse_id, line.qty)
        moves: list[ledger.MoveIn] = []
        for lot_id, q in picks:
            for kind, house, signed in (
                ("transfer_out", doc.from_warehouse_id, -q),
                ("transfer_in", doc.to_warehouse_id, q),
            ):
                moves.append(
                    ledger.MoveIn(
                        item_id=item.id,
                        warehouse_id=house,
                        qty=signed,
                        move_kind=kind,
                        doc_kind=KIND,
                        doc_id=doc.id,
                        doc_line_id=line.id,
                        doc_date=doc.doc_date,
                        lot_id=lot_id,
                    )
                )
        ledger.post_moves(ctx, moves)
    docs.mark_posted(ctx, doc)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, TransferRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        date_guard.check(ctx, doc.doc_date, KIND)
        ledger.reverse_moves(ctx, KIND, doc.id)
    docs.mark_voided(ctx, doc, reason)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def out(ctx: CommandContext, doc: TransferRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, TransferLineRow, doc)
    names = dl.Names(ctx).load(
        {r.item_id for r in rows},
        {doc.from_warehouse_id, doc.to_warehouse_id},
        {r.lot_id for r in rows if r.lot_id is not None},
    )
    data = docs.header_out(
        doc,
        lines=[
            {
                "id": str(r.id),
                "line_no": r.line_no,
                **names.item(r.item_id),
                "qty": dl.fmt(r.qty),
                "lot_id": str(r.lot_id) if r.lot_id else None,
                "lot_no": names.lot_no(r.lot_id),
            }
            for r in rows
        ],
        flow=[],
        void=dl.void_state(doc),
        next_action=dl.next_post(doc, "確認調撥"),
    )
    data["from_warehouse_id"] = str(doc.from_warehouse_id)
    data["from_warehouse_name"] = names.warehouse_name(doc.from_warehouse_id)
    data["to_warehouse_id"] = str(doc.to_warehouse_id)
    data["to_warehouse_name"] = names.warehouse_name(doc.to_warehouse_id)
    return data


def summary(ctx: CommandContext, doc: TransferRow) -> dict[str, Any]:
    names = dl.Names(ctx).load(set(), {doc.from_warehouse_id, doc.to_warehouse_id})
    source = names.warehouse_name(doc.from_warehouse_id)
    party = f"{source} → {names.warehouse_name(doc.to_warehouse_id)}"
    return dl.summary(doc, party)
