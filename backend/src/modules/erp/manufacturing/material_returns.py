"""退料單（`MR`／`mfg_material_return`，子專案 2 §5.9）：把領了沒用完的材料退回倉庫。

- 表頭 `work_order_id`、`warehouse_id`（預設工單的領料倉）；明細 `{wo_material_id, qty, lot_no}`：
  用料必須屬於這張工單（否則 422 `payload_invalid`）；同一項材料的退料量合計不能超過
  `已領 − 已退`（422 `return_qty_exceeds`）；批號商品必填批號（422 `lot_required`），而且必須是
  這張工單已領出（領料單或完工入庫倒扣）、還沒退完的既有批號（`work_orders.taken_lots`，與工單
  輸出的 `returnable_lots` 相同；否則 404 `lot_missing`；退料不建立新批號）。
- 由 `{source_kind: "mfg_work_order", source_id}` 建立時，帶入每項材料已領未退的量。
- 過帳：工單必須是已下達、生產中或已完工；寫 `material_return` 異動（正數量）並加 `returned_qty`。
- 作廢：工單不是已結案；反向異動（退回的材料已被用掉時 409 `stock_insufficient`）並扣回
  `returned_qty`。
- 一般工單的倒扣維持累計淨額公式 `need(累計完工) − (已領 − 已退)`：退回的材料沒有被耗用，之後的
  完工入庫會把它扣回（耗用回到標準用量）。
- 委外工單不能退料（建立、修改、過帳都 422 `payload_invalid`「協力廠的剩料請用調撥單從
  「{供應商}（委外）」倉調回」）：委外的耗用是完工入庫從協力廠倉倒扣的量，退料會讓之後的倒扣
  把交回的量再扣一次；協力廠的剩料一律以調撥單從協力廠倉調回。工單的 `create_actions` 也不帶
  「退料」。
- 建立、過帳、作廢都經 `date_guard.check`；過帳與作廢最後寫 `inventory.available_changed`，
  不寫任何會計事件。
"""

import uuid
from decimal import Decimal
from typing import Any

from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import availability, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import LotRow
from src.modules.erp.manufacturing import issues, subcontract, work_orders
from src.modules.erp.manufacturing.wo_entity import (
    MaterialReturnLineRow,
    MaterialReturnRow,
    WoMaterialRow,
    WorkOrderRow,
)
from src.platform import audit
from src.platform.context import CommandContext

KIND = "mfg_material_return"
PREFIX = "material_return"
HEADER_KEYS = {"doc_date", "notes", "warehouse_id", "lines"}
CREATE_KEYS = HEADER_KEYS | {"work_order_id", "source_kind", "source_id"}
LINE_KEYS = {"wo_material_id", "qty", "lot_no"}

docs.register_doc_table(KIND, MaterialReturnRow, code="MR", label="退料單", action_prefix=PREFIX)
audit.register_table(KIND, ("doc_date", "status", "notes", "work_order_id", "warehouse_id"))


def _issued_lot(ctx: CommandContext, wo: WorkOrderRow, item: ItemRow, lot_no: str) -> LotRow:
    """退料的批號：必須是這張工單已領出（領料單或完工入庫倒扣）、還沒退完的既有批號
    （`work_orders.taken_lots`），否則 404 lot_missing。退料不建立新批號（打錯的批號不能變成
    一個新批號）。"""
    found = lots.find_lot(ctx.db, wo.workspace_id, item.id, lot_no)
    if found is None or found.id not in work_orders.taken_lots(ctx, wo).get(item.id, {}):
        raise lots.lot_missing()
    return found


def _require_plain(ctx: CommandContext, wo: WorkOrderRow) -> None:
    """委外工單不能退料（422 payload_invalid），剩料以調撥單從協力廠倉調回。"""
    if wo.subcontract:
        house = subcontract.warehouse_name(ctx, wo)
        raise dl.payload_invalid(f"協力廠的剩料請用調撥單從「{house}」倉調回")


def _returnable(m: WoMaterialRow) -> Decimal:
    return Decimal(m.issued_qty) - Decimal(m.returned_qty)


def _check_limits(
    ctx: CommandContext,
    rows: list[MaterialReturnLineRow],
    materials: dict[uuid.UUID, WoMaterialRow],
    wo: WorkOrderRow,
) -> None:
    """同一項材料的退料量合計不能超過 `已領 − 已退`；批號商品每個批號也不能超過這張工單
    從該批號領出未退的量（`work_orders.taken_lots`），否則 422 return_qty_exceeds。"""
    _check_lot_limits(ctx, rows, wo)
    totals: dict[uuid.UUID, Decimal] = {}
    for r in rows:
        totals[r.wo_material_id] = totals.get(r.wo_material_id, Decimal(0)) + Decimal(r.qty)
    for material_id, qty in totals.items():
        m = materials[material_id]
        left = _returnable(m)
        if qty > left:
            item = issues.item_of(ctx, m)
            raise Problem(
                422,
                "return_qty_exceeds",
                f"『{item.name}』已領未退只有 {format_qty(max(left, Decimal(0)))} "
                f"{item.stock_unit}，這張要退 {format_qty(qty)} {item.stock_unit}。"
                "請把退料數量改小",
                detail={
                    "item_id": str(item.id),
                    "returnable": format_qty(max(left, Decimal(0))),
                    "requested": format_qty(qty),
                },
            )


def _check_lot_limits(
    ctx: CommandContext, rows: list[MaterialReturnLineRow], wo: WorkOrderRow
) -> None:
    by_lot: dict[tuple[uuid.UUID, str], Decimal] = {}
    for r in rows:
        if r.lot_no:
            key = (r.item_id, r.lot_no)
            by_lot[key] = by_lot.get(key, Decimal(0)) + Decimal(r.qty)
    if not by_lot:
        return
    taken = work_orders.taken_lots(ctx, wo)
    for (item_id, lot_no), qty in by_lot.items():
        found = lots.find_lot(ctx.db, wo.workspace_id, item_id, lot_no)
        left = taken.get(item_id, {}).get(found.id, Decimal(0)) if found else Decimal(0)
        if qty > left:
            item = dl.any_item(ctx, item_id)
            raise Problem(
                422,
                "return_qty_exceeds",
                f"『{item.name}』批號 {lot_no} 這張工單領出未退只有 {format_qty(left)} "
                f"{item.stock_unit}，這張要退 {format_qty(qty)} {item.stock_unit}。"
                "請把退料數量改小或改用其他批號",
                detail={
                    "item_id": str(item.id),
                    "lot_no": lot_no,
                    "returnable": format_qty(left),
                    "requested": format_qty(qty),
                },
            )


def _lines(
    ctx: CommandContext, raw_lines: list[dict[str, Any]], wo: WorkOrderRow
) -> list[MaterialReturnLineRow]:
    materials = issues.materials_by_id(ctx, wo)
    out: list[MaterialReturnLineRow] = []
    for raw in raw_lines:
        dl.only_keys(raw, LINE_KEYS)
        material = issues.material_of(materials, raw.get("wo_material_id"))
        item = issues.item_of(ctx, material)
        lot_no = lots.clean_lot_no(raw.get("lot_no")) if item.lot_tracked else None
        if item.lot_tracked:
            if lot_no is None:
                raise lots.lot_required(item)
            lot_no = _issued_lot(ctx, wo, item, lot_no).lot_no
        out.append(
            MaterialReturnLineRow(
                workspace_id=wo.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                wo_material_id=material.id,
                item_id=item.id,
                qty=dl.qty(raw.get("qty"), item),
                lot_no=lot_no,
            )
        )
    _check_limits(ctx, out, materials, wo)
    return out


def _prefill(ctx: CommandContext, wo: WorkOrderRow) -> list[MaterialReturnLineRow]:
    """每項材料已領未退的量（大於 0 的才帶入）；批號由使用者填寫。"""
    out = [
        MaterialReturnLineRow(
            workspace_id=wo.workspace_id,
            doc_id=uuid.uuid4(),
            line_no=0,
            wo_material_id=m.id,
            item_id=m.item_id,
            qty=_returnable(m),
        )
        for m in work_orders.materials_of(ctx, wo)
        if _returnable(m) > 0
    ]
    if not out:
        raise Problem(409, "nothing_to_return", "這張工單沒有已領未退的材料，不需要退料")
    return out


# --- 命令 -------------------------------------------------------------------------------


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, CREATE_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    wo = issues.work_order_of(ctx, body)
    work_orders.require_open(wo, "退料")
    _require_plain(ctx, wo)
    house = (
        dl.warehouse(ctx, body["warehouse_id"])
        if body.get("warehouse_id") not in (None, "")
        else dl.warehouse(ctx, wo.issue_warehouse_id)
    )
    from_source = body.get("source_kind") not in (None, "")
    if body.get("lines") is None and from_source:
        rows = _prefill(ctx, wo)
    else:
        rows = _lines(ctx, dl.raw_lines(body), wo)
    doc = docs.new_doc(
        ctx,
        MaterialReturnRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        source_kind=issues.SOURCE_KIND if from_source else None,
        source_id=wo.id if from_source else None,
        work_order_id=wo.id,
        warehouse_id=house.id,
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, MaterialReturnLineRow, doc, rows)
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, HEADER_KEYS)
    doc = docs.load(ctx, MaterialReturnRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    wo = docs.load(ctx, WorkOrderRow, doc.work_order_id)
    _require_plain(ctx, wo)
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "warehouse_id" in body:
        value = body.get("warehouse_id")
        doc.warehouse_id = dl.warehouse(
            ctx, value if value not in (None, "") else wo.issue_warehouse_id
        ).id
    if "lines" in body:
        docs.replace_lines(ctx, MaterialReturnLineRow, doc, _lines(ctx, dl.raw_lines(body), wo))
    docs.touch(ctx, doc)
    return str(doc.id)


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, MaterialReturnRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    wo = docs.load(ctx, WorkOrderRow, doc.work_order_id)
    work_orders.require_open(wo, "退料")
    _require_plain(ctx, wo)
    dl.warehouse(ctx, doc.warehouse_id)
    company = ctx.require_workspace()
    rows = dl.lines_of(ctx, MaterialReturnLineRow, doc)
    if not rows:
        raise dl.payload_invalid("退料單沒有明細")
    issues.lock_materials(ctx, {r.wo_material_id for r in rows}, company.id)
    materials = issues.materials_by_id(ctx, wo)
    for line in rows:
        issues.material_of(materials, line.wo_material_id)
    _check_limits(ctx, rows, materials, wo)
    moves: list[ledger.MoveIn] = []
    for line in rows:
        item = dl.any_item(ctx, line.item_id)
        lot_id: uuid.UUID | None = None
        if item.lot_tracked:
            if line.lot_no is None:
                raise lots.lot_required(item)
            lot_id = _issued_lot(ctx, wo, item, line.lot_no).id
        line.lot_id = lot_id
        ctx.db.add(line)
        material = materials[line.wo_material_id]
        material.returned_qty = Decimal(material.returned_qty) + Decimal(line.qty)
        ctx.db.add(material)
        moves.append(
            ledger.MoveIn(
                item_id=item.id,
                warehouse_id=doc.warehouse_id,
                qty=Decimal(line.qty),
                move_kind="material_return",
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
    doc = docs.load(ctx, MaterialReturnRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        date_guard.check(ctx, doc.doc_date, KIND)
        wo = docs.load(ctx, WorkOrderRow, doc.work_order_id)
        work_orders.require_not_closed(wo, "作廢退料單")
        rows = dl.lines_of(ctx, MaterialReturnLineRow, doc)
        company = ctx.require_workspace()
        issues.lock_materials(ctx, {r.wo_material_id for r in rows}, company.id)
        materials = issues.materials_by_id(ctx, wo)
        for line in rows:
            material = issues.material_of(materials, line.wo_material_id)
            material.returned_qty = Decimal(material.returned_qty) - Decimal(line.qty)
            ctx.db.add(material)
        ledger.reverse_moves(ctx, KIND, doc.id)
    docs.mark_voided(ctx, doc, reason)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------


def out(ctx: CommandContext, doc: MaterialReturnRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, MaterialReturnLineRow, doc)
    wo = ctx.db.get(WorkOrderRow, {"workspace_id": doc.workspace_id, "id": doc.work_order_id})
    names = dl.Names(ctx).load(
        {r.item_id for r in rows},
        {doc.warehouse_id},
        {r.lot_id for r in rows if r.lot_id is not None},
    )
    data = docs.header_out(
        doc,
        lines=[issues.line_out(r, names, r.lot_no or names.lot_no(r.lot_id)) for r in rows],
        flow=issues.wo_flow(wo, doc, "退料單"),
        void=issues.void_state(ctx, doc, "退料單"),
        next_action=dl.next_post(doc, "確認退料"),
    )
    data.update(issues.header_fields(doc, wo, names))
    return data


def summary(ctx: CommandContext, doc: MaterialReturnRow) -> dict[str, Any]:
    return issues.summary_of(ctx, doc)
