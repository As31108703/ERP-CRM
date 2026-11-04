"""調整單（`AJ`／`inv_adjust`，子專案 2 §5.4）：報廢、樣品、其他出入庫，必須選原因。

- 表頭 `warehouse_id`、`reason`（`scrap|sample|other`，必填）；
- 明細 `{item_id, direction: in|out, qty, lot_id?, lot_no?, expiry_date?}`；
  `scrap`、`sample` 只能出庫；
  入庫的批號商品要指定既有批號或填新批號，出庫沒有指定批號時先到期先出；
- 過帳寫 `adjust_in`／`adjust_out`（`reason` 欄位），`inflow_value_minor` 為 NULL（以月平均成本
  入帳，見成本結算），並寫一筆 `inventory.adjustment_posted`；作廢寫反向異動與反向事件
  （`reversal: true`、`reverses_event_id` 指回原事件，數量取負）。

`inventory.adjustment_posted` 的 payload（盤點單也用）：
`{schema: 1, warehouse_id, reason, lines: [{item_id, item_type, qty, reason}], reversal}`，
`qty` 有正負（入庫為正），以十進位字串表示。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from src.modules.erp import date_guard
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import availability, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import AdjustLineRow, AdjustRow
from src.platform import audit, events
from src.platform.context import CommandContext
from src.platform.events import BusinessEventRow

KIND = "inv_adjust"
PREFIX = "adjust"
EVENT_TYPE = "inventory.adjustment_posted"
REASONS = ("scrap", "sample", "other")
OUT_ONLY = frozenset({"scrap", "sample"})
BODY_KEYS = {"doc_date", "notes", "warehouse_id", "reason", "lines"}
LINE_KEYS = {"item_id", "direction", "qty", "lot_id", "lot_no", "expiry_date"}

docs.register_doc_table(KIND, AdjustRow, code="AJ", label="調整單", action_prefix=PREFIX)
audit.register_table(KIND, ("doc_date", "status", "notes", "warehouse_id", "reason", "void_reason"))


# --- 事件（盤點單共用） ------------------------------------------------------------------


def emit_posted(
    ctx: CommandContext,
    doc: Any,
    *,
    warehouse_id: uuid.UUID,
    reason: str,
    lines: list[tuple[uuid.UUID, Decimal, str]],
) -> int:
    """寫一筆 `inventory.adjustment_posted`；`lines` 是 (商品, 有正負的數量, 原因)。"""
    company = ctx.require_workspace()
    ids = {item for item, _, _ in lines}
    types = dict(
        ctx.db.execute(
            select(ItemRow.id, ItemRow.item_type).where(
                ItemRow.workspace_id == company.id, ItemRow.id.in_(ids)
            )
        ).all()
    )
    payload = {
        "schema": 1,
        "warehouse_id": str(warehouse_id),
        "reason": reason,
        "lines": [
            {
                "item_id": str(item),
                "item_type": types.get(item),
                "qty": format_qty(q),
                "reason": line_reason,
            }
            for item, q, line_reason in lines
        ],
        "reversal": False,
    }
    return events.emit(ctx, EVENT_TYPE, dl.doc_ref(doc), payload, occurred_on=doc.doc_date)


def emit_reversal(ctx: CommandContext, doc: Any) -> int | None:
    """作廢：找到單據的原事件，寫一筆數量取負、`reversal: true` 的同型別事件。"""
    company = ctx.require_workspace()
    original = ctx.db.execute(
        select(BusinessEventRow)
        .where(BusinessEventRow.company_id == company.id)
        .where(BusinessEventRow.event_type == EVENT_TYPE)
        .where(BusinessEventRow.doc_kind == docs.table_of(doc).kind)
        .where(BusinessEventRow.doc_id == doc.id)
        .where(BusinessEventRow.reverses_event_id.is_(None))  # type: ignore[union-attr]
        .order_by(BusinessEventRow.id.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).scalar_one_or_none()
    if original is None:
        return None
    payload = dict(original.payload)
    payload["lines"] = [
        {**line, "qty": format_qty(-Decimal(line["qty"]))} for line in payload.get("lines", [])
    ]
    payload["reversal"] = True
    return events.emit(
        ctx,
        EVENT_TYPE,
        dl.doc_ref(doc),
        payload,
        reverses_event_id=original.id,
        occurred_on=doc.doc_date,
    )


# --- 解析 -------------------------------------------------------------------------------


def _reason(value: object) -> str:
    if value not in REASONS:
        raise dl.payload_invalid("請選擇調整原因：報廢、樣品或其他")
    return str(value)


def _lines(ctx: CommandContext, body: dict[str, Any], reason: str) -> list[AdjustLineRow]:
    out: list[AdjustLineRow] = []
    for raw in dl.raw_lines(body):
        dl.only_keys(raw, LINE_KEYS)
        item = dl.stocked_item(ctx, raw.get("item_id"))
        direction = raw.get("direction")
        if direction not in ("in", "out"):
            raise dl.payload_invalid("每一列要選入庫或出庫")
        if direction == "in" and reason in OUT_ONLY:
            raise dl.payload_invalid("報廢與樣品只能出庫；要入庫請把原因改成「其他」")
        q = dl.qty(raw.get("qty"), item)
        lot_id = None
        lot_no = None
        expiry = None
        if item.lot_tracked:
            if raw.get("lot_id") not in (None, ""):
                lot_id = lots.get_lot(ctx, item, raw.get("lot_id")).id
            elif direction == "in":
                lot_no = lots.clean_lot_no(raw.get("lot_no"))
                if lot_no is None:
                    raise lots.lot_required(item)
                expiry = dl.optional_date(raw.get("expiry_date"), "有效期限")
        out.append(
            AdjustLineRow(
                workspace_id=item.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                item_id=item.id,
                direction=str(direction),
                qty=q,
                lot_id=lot_id,
                lot_no=lot_no,
                expiry_date=expiry,
            )
        )
    return out


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, BODY_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    house = dl.warehouse(ctx, body.get("warehouse_id"))
    reason = _reason(body.get("reason"))
    doc = docs.new_doc(
        ctx,
        AdjustRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        warehouse_id=house.id,
        reason=reason,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, AdjustLineRow, doc, _lines(ctx, body, reason))
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, BODY_KEYS)
    doc = docs.load(ctx, AdjustRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "warehouse_id" in body:
        doc.warehouse_id = dl.warehouse(ctx, body.get("warehouse_id")).id
    if "reason" in body:
        doc.reason = _reason(body.get("reason"))
    if "lines" in body:
        docs.replace_lines(ctx, AdjustLineRow, doc, _lines(ctx, body, doc.reason))
    elif "reason" in body and doc.reason in OUT_ONLY:
        if any(r.direction == "in" for r in dl.lines_of(ctx, AdjustLineRow, doc)):
            raise dl.payload_invalid("報廢與樣品只能出庫；要入庫請把原因改成「其他」")
    docs.touch(ctx, doc)
    return str(doc.id)


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, AdjustRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    dl.warehouse(ctx, doc.warehouse_id)
    company = ctx.require_workspace()
    event_lines: list[tuple[uuid.UUID, Decimal, str]] = []
    for line in dl.lines_of(ctx, AdjustLineRow, doc):
        item = dl.stocked_item(ctx, line.item_id)
        incoming = line.direction == "in"
        if incoming:
            lot_id = line.lot_id or lots.resolve_lot(
                ctx, item, line.lot_no, line.expiry_date, doc.doc_date
            )
            picks: list[tuple[uuid.UUID | None, Decimal]] = [(lot_id, line.qty)]
        elif line.lot_id is not None or not item.lot_tracked:
            picks = [(line.lot_id, line.qty)]
        else:
            picks = list(lots.pick_fefo(ctx.db, company.id, item.id, doc.warehouse_id, line.qty))
        ledger.post_moves(
            ctx,
            [
                ledger.MoveIn(
                    item_id=item.id,
                    warehouse_id=doc.warehouse_id,
                    qty=q if incoming else -q,
                    move_kind="adjust_in" if incoming else "adjust_out",
                    doc_kind=KIND,
                    doc_id=doc.id,
                    doc_line_id=line.id,
                    doc_date=doc.doc_date,
                    lot_id=lot_id,
                    reason=doc.reason,
                )
                for lot_id, q in picks
            ],
        )
        event_lines.append((item.id, line.qty if incoming else -line.qty, doc.reason))
    emit_posted(ctx, doc, warehouse_id=doc.warehouse_id, reason=doc.reason, lines=event_lines)
    docs.mark_posted(ctx, doc)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, AdjustRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.POSTED, verb="作廢")
    date_guard.check(ctx, doc.doc_date, KIND)
    ledger.reverse_moves(ctx, KIND, doc.id)
    emit_reversal(ctx, doc)
    docs.mark_voided(ctx, doc, reason)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


REASON_LABELS = {"scrap": "報廢", "sample": "樣品", "other": "其他"}


def out(ctx: CommandContext, doc: AdjustRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, AdjustLineRow, doc)
    names = dl.Names(ctx).load(
        {r.item_id for r in rows}, {doc.warehouse_id}, {r.lot_id for r in rows if r.lot_id}
    )
    data = docs.header_out(
        doc,
        lines=[
            {
                "id": str(r.id),
                "line_no": r.line_no,
                **names.item(r.item_id),
                "direction": r.direction,
                "qty": dl.fmt(r.qty),
                "lot_id": str(r.lot_id) if r.lot_id else None,
                "lot_no": names.lot_no(r.lot_id) or r.lot_no,
                "expiry_date": r.expiry_date.isoformat() if r.expiry_date else None,
            }
            for r in rows
        ],
        flow=[],
        void=dl.void_state(doc),
        next_action=dl.next_post(doc, "確認調整"),
    )
    data["warehouse_id"] = str(doc.warehouse_id)
    data["warehouse_name"] = names.warehouse_name(doc.warehouse_id)
    data["reason"] = doc.reason
    data["reason_label"] = REASON_LABELS[doc.reason]
    return data


def summary(ctx: CommandContext, doc: AdjustRow) -> dict[str, Any]:
    names = dl.Names(ctx).load(set(), {doc.warehouse_id})
    return dl.summary(doc, names.warehouse_name(doc.warehouse_id))
