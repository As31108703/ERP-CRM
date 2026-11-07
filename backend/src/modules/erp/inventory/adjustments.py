"""調整單（`AJ`／`inv_adjust`，子專案 2 §5.4）：報廢、樣品、其他出入庫，必須選原因。

- 表頭 `warehouse_id?`、`reason`（`scrap|sample|other`，必填）；
- 明細 `{item_id, warehouse_id?, direction: in|out, qty, lot_id?, lot_no?, expiry_date?}`；倉庫依
  明細 → 表頭 → 公司唯一的倉庫（都沒有 422 `warehouse_required`）；`scrap`、`sample` 只能出庫；
  入庫的批號商品要指定既有批號或填新批號；出庫可指定既有批號（`lot_id` 或 `lot_no`，找不到 404
  `lot_missing`），沒有指定時先到期先出；
- 過帳寫 `adjust_in`／`adjust_out`（`reason` 欄位），`inflow_value_minor` 為 NULL（以月平均成本
  入帳，見成本結算），並寫一筆 `inventory.adjustment_posted`；作廢：草稿直接作廢；
  已過帳的寫反向異動與反向事件（`reversal: true`、`reverses_event_id` 指回原事件，數量取負）。

`inventory.adjustment_posted` 的 payload（盤點單也用）：
`{schema: 1, warehouse_id, reason, lines: [{item_id, item_type, warehouse_id, qty, reason}],
reversal}`，`qty` 有正負（入庫為正），以十進位字串表示；表頭 `warehouse_id` 在明細跨倉時為 null。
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
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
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
LINE_KEYS = {"item_id", "warehouse_id", "direction", "qty", "lot_id", "lot_no", "expiry_date"}

docs.register_doc_table(KIND, AdjustRow, code="AJ", label="調整單", action_prefix=PREFIX)
audit.register_table(KIND, ("doc_date", "status", "notes", "warehouse_id", "reason", "void_reason"))


# --- 事件（盤點單共用） ------------------------------------------------------------------


EventLine = tuple[uuid.UUID, uuid.UUID, Decimal, str]


def emit_posted(
    ctx: CommandContext,
    doc: Any,
    *,
    warehouse_id: uuid.UUID | None,
    reason: str,
    lines: list[EventLine],
) -> int:
    """寫一筆 `inventory.adjustment_posted`；`lines` 是 (商品, 倉庫, 有正負的數量, 原因)。
    表頭 `warehouse_id` 是單據的表頭倉庫；沒有表頭倉庫時，明細都在同一倉就是那一倉，否則 null。"""
    company = ctx.require_workspace()
    ids = {item for item, _, _, _ in lines}
    types = dict(
        ctx.db.execute(
            select(ItemRow.id, ItemRow.item_type).where(
                ItemRow.workspace_id == company.id, ItemRow.id.in_(ids)
            )
        ).all()
    )
    houses = {house for _, house, _, _ in lines}
    if warehouse_id is None and len(houses) == 1:
        warehouse_id = next(iter(houses))
    payload = {
        "schema": 1,
        "warehouse_id": str(warehouse_id) if warehouse_id is not None else None,
        "reason": reason,
        "lines": [
            {
                "item_id": str(item),
                "item_type": types.get(item),
                "warehouse_id": str(house),
                "qty": format_qty(q),
                "reason": line_reason,
            }
            for item, house, q, line_reason in lines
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


def _lines(
    ctx: CommandContext, body: dict[str, Any], reason: str, header: WarehouseRow | None
) -> list[AdjustLineRow]:
    out: list[AdjustLineRow] = []
    for raw in dl.raw_lines(body):
        dl.only_keys(raw, LINE_KEYS)
        item = dl.stocked_item(ctx, raw.get("item_id"))
        house = dl.line_warehouse(ctx, raw.get("warehouse_id"), header)
        direction = raw.get("direction")
        if direction not in ("in", "out"):
            raise dl.payload_invalid("每一列要選入庫或出庫")
        if direction == "in" and reason in OUT_ONLY:
            raise dl.payload_invalid("報廢與樣品只能出庫；要入庫請把原因改成「其他」")
        q = dl.qty(raw.get("qty"), item)
        lot_no = None
        expiry = None
        if direction == "in":
            lot_id, lot_no = lots.inbound_lot(ctx, item, raw)
            if lot_no is not None:
                expiry = dl.optional_date(raw.get("expiry_date"), "有效期限")
        else:
            lot_id = lots.outbound_lot(ctx, item, raw)
        out.append(
            AdjustLineRow(
                workspace_id=item.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                item_id=item.id,
                warehouse_id=house.id,
                direction=str(direction),
                qty=q,
                lot_id=lot_id,
                lot_no=lot_no,
                expiry_date=expiry,
            )
        )
    return out


def _header_house(ctx: CommandContext, value: object) -> WarehouseRow | None:
    return dl.warehouse(ctx, value) if value not in (None, "") else None


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, BODY_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    house = _header_house(ctx, body.get("warehouse_id"))
    reason = _reason(body.get("reason"))
    lines = _lines(ctx, body, reason, house)
    doc = docs.new_doc(
        ctx,
        AdjustRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        warehouse_id=house.id if house is not None else None,
        reason=reason,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, AdjustLineRow, doc, lines)
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, BODY_KEYS)
    doc = docs.load(ctx, AdjustRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "reason" in body:
        doc.reason = _reason(body.get("reason"))
    old_house = doc.warehouse_id
    if "warehouse_id" in body:
        house = _header_house(ctx, body.get("warehouse_id"))
        doc.warehouse_id = house.id if house is not None else None
    header = dl.warehouse(ctx, doc.warehouse_id) if doc.warehouse_id is not None else None
    if "lines" in body:
        docs.replace_lines(ctx, AdjustLineRow, doc, _lines(ctx, body, doc.reason, header))
    else:
        rows = dl.lines_of(ctx, AdjustLineRow, doc)
        if doc.reason in OUT_ONLY and any(r.direction == "in" for r in rows):
            raise dl.payload_invalid("報廢與樣品只能出庫；要入庫請把原因改成「其他」")
        # 只改表頭倉庫時，原本跟著表頭的明細一起換倉
        if header is not None and old_house is not None and header.id != old_house:
            for r in rows:
                if r.warehouse_id == old_house:
                    r.warehouse_id = header.id
                    ctx.db.add(r)
    docs.touch(ctx, doc)
    return str(doc.id)


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, AdjustRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    company = ctx.require_workspace()
    event_lines: list[EventLine] = []
    for line in dl.lines_of(ctx, AdjustLineRow, doc):
        item = dl.stocked_item(ctx, line.item_id)
        dl.warehouse(ctx, line.warehouse_id)
        incoming = line.direction == "in"
        if incoming:
            lot_id = line.lot_id or lots.resolve_lot(
                ctx, item, line.lot_no, line.expiry_date, doc.doc_date
            )
            picks: list[tuple[uuid.UUID | None, Decimal]] = [(lot_id, line.qty)]
        elif line.lot_id is not None or not item.lot_tracked:
            picks = [(line.lot_id, line.qty)]
        else:
            picks = list(lots.pick_fefo(ctx.db, company.id, item.id, line.warehouse_id, line.qty))
        ledger.post_moves(
            ctx,
            [
                ledger.MoveIn(
                    item_id=item.id,
                    warehouse_id=line.warehouse_id,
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
        signed = line.qty if incoming else -line.qty
        event_lines.append((item.id, line.warehouse_id, signed, doc.reason))
    emit_posted(ctx, doc, warehouse_id=doc.warehouse_id, reason=doc.reason, lines=event_lines)
    docs.mark_posted(ctx, doc)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, AdjustRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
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
        {r.item_id for r in rows},
        {r.warehouse_id for r in rows} | ({doc.warehouse_id} if doc.warehouse_id else set()),
        {r.lot_id for r in rows if r.lot_id},
    )
    data = docs.header_out(
        doc,
        lines=[
            {
                "id": str(r.id),
                "line_no": r.line_no,
                **names.item(r.item_id),
                "warehouse_id": str(r.warehouse_id),
                "warehouse_name": names.warehouse_name(r.warehouse_id),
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
    data["warehouse_id"] = str(doc.warehouse_id) if doc.warehouse_id else None
    data["warehouse_name"] = names.warehouse_name(doc.warehouse_id) if doc.warehouse_id else None
    data["reason"] = doc.reason
    data["reason_label"] = REASON_LABELS[doc.reason]
    return data


def summary(ctx: CommandContext, doc: AdjustRow) -> dict[str, Any]:
    houses = set(
        ctx.db.execute(
            select(AdjustLineRow.warehouse_id).where(
                AdjustLineRow.workspace_id == doc.workspace_id, AdjustLineRow.doc_id == doc.id
            )
        ).scalars()
    )
    if doc.warehouse_id is not None:
        houses.add(doc.warehouse_id)
    names = dl.Names(ctx).load(set(), houses)
    return dl.summary(doc, "、".join(sorted(filter(None, map(names.warehouse_name, houses)))))
