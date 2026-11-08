"""領料單（`MI`／`mfg_issue`，子專案 2 §5.9）：從倉庫領出材料給工單使用。

- 表頭 `work_order_id`（公司內的工單，否則 404 `doc_missing`）、`warehouse_id`（預設工單的領料倉）、
  `over_issue_reason`；明細 `{wo_material_id, qty, lot_no?}`：用料必須屬於這張工單（否則 422
  `payload_invalid`），商品由用料帶出；批號沒填時過帳依先到期先出（`lots.pick_fefo`）。
- 由 `{source_kind: "mfg_work_order", source_id}` 建立時，帶入每項非倒扣料的
  `max(應領 − (已領 − 已退), 0)`（大於 0 的才帶入）；都已領足時帶入應領量，讓使用者改成要補領的
  數量（過帳時須填超領原因）。
- 過帳：工單必須是已下達、生產中或已完工；寫 `issue` 異動（負數量）並加 `issued_qty`；
  過帳後任何一項 `已領 − 已退 > 應領` 而沒有填超領原因時 422 `issue_reason_required`；
  庫存不足 409 `stock_insufficient`。第一筆領料讓已下達的工單改為生產中。
- 作廢：工單不是已結案；反向異動並扣回 `issued_qty`；會讓已領少於已退時不能作廢
  （409 `doc_has_downstream`，請先作廢退料單）；已過帳的完工入庫用到這些材料（任一項材料扣回後
  `已領 − 已退` 少於累計完工量的應耗用量 `need(完工數量)`）時也不能作廢（請先作廢完工入庫單），
  否則完工入庫的耗用會悄悄消失。單據輸出的 `void` 同樣顯示這些原因。
- 委外工單的領料單是「發料到協力廠」：帶入每項用料的 `max(應領 − 已發, 0)`（都發足時帶入應領量），
  過帳寫自家倉 `subcontract_out`（負）與協力廠倉 `subcontract_in`（正，同一批號），加 `sent_qty`、
  **不**加 `issued_qty`（委外的耗用在完工入庫時從協力廠倉倒扣），不檢查超領原因；作廢反向兩筆
  異動並扣回 `sent_qty`；協力廠倉的該項材料已被完工入庫倒扣（在庫少於這張發進去的量）時不能作廢
  （409 `doc_has_downstream`，請先作廢完工入庫單），單據輸出的 `void` 同樣顯示這個原因。
  發料倉不能是協力廠倉（422 `payload_invalid`）。
  協力廠的剩料以調撥單從協力廠倉調回。
- 建立、過帳、作廢都經 `date_guard.check`；過帳與作廢最後寫 `inventory.available_changed`，
  不寫任何會計事件。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.common import docs, master
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import availability, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.modules.erp.manufacturing import boms, subcontract, work_orders
from src.modules.erp.manufacturing.wo_entity import (
    IssueLineRow,
    IssueRow,
    WoMaterialRow,
    WorkOrderRow,
)
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.records import parse_id

KIND = "mfg_issue"
PREFIX = "material_issue"
SOURCE_KIND = work_orders.KIND
REASON_MAX = 200
HEADER_KEYS = {"doc_date", "notes", "warehouse_id", "over_issue_reason", "lines"}
CREATE_KEYS = HEADER_KEYS | {"work_order_id", "source_kind", "source_id"}
LINE_KEYS = {"wo_material_id", "qty", "lot_no", "lot_id"}
SEND_LABEL = "發料到協力廠"
CONSUMED_REASON = "協力廠倉的材料已被完工入庫倒扣或調出，請先作廢那張完工入庫單或把材料調回協力廠倉"

docs.register_doc_table(KIND, IssueRow, code="MI", label="領料單", action_prefix=PREFIX)
audit.register_table(
    KIND,
    ("doc_date", "status", "notes", "work_order_id", "warehouse_id", "over_issue_reason"),
)


# --- 工單與用料（退料單共用） -------------------------------------------------------------


def work_order_of(ctx: CommandContext, body: dict[str, Any]) -> WorkOrderRow:
    """建立領料單、退料單的工單：`work_order_id`，
    或 `{source_kind: "mfg_work_order", source_id}`。"""
    kind = body.get("source_kind")
    if kind not in (None, ""):
        if kind != SOURCE_KIND:
            raise dl.payload_invalid("只能由工單建立")
        given = body.get("work_order_id")
        if given not in (None, "") and str(given) != str(body.get("source_id")):
            raise dl.payload_invalid("來源工單與指定的工單不同")
        return docs.load(ctx, WorkOrderRow, body.get("source_id"))
    if body.get("work_order_id") in (None, ""):
        raise dl.payload_invalid("請選擇工單")
    return docs.load(ctx, WorkOrderRow, body.get("work_order_id"))


def materials_by_id(ctx: CommandContext, wo: WorkOrderRow) -> dict[uuid.UUID, WoMaterialRow]:
    return {m.id: m for m in work_orders.materials_of(ctx, wo)}


def material_of(materials: dict[uuid.UUID, WoMaterialRow], value: object) -> WoMaterialRow:
    """這張工單的用料；不存在、屬於其他工單或其他公司時 422 payload_invalid。"""
    parsed = parse_id(value)
    found = materials.get(parsed) if parsed is not None else None
    if found is None:
        raise dl.payload_invalid("明細的材料不是這張工單的用料")
    return found


def lock_materials(ctx: CommandContext, ids: set[uuid.UUID], company_id: uuid.UUID) -> None:
    """過帳與作廢前鎖住要更新累計量的用料列（公司列鎖之外的保障）。"""
    if ids:
        ctx.db.execute(
            select(WoMaterialRow.id)
            .where(WoMaterialRow.workspace_id == company_id, WoMaterialRow.id.in_(ids))
            .with_for_update()
        ).all()


def item_of(ctx: CommandContext, material: WoMaterialRow) -> ItemRow:
    return dl.any_item(ctx, material.item_id)


# --- 解析 -------------------------------------------------------------------------------


def _reason(body: dict[str, Any]) -> str | None:
    return master.text_value(
        body.get("over_issue_reason"),
        field="over_issue_reason",
        max_len=REASON_MAX,
        code="payload_invalid",
    )


def _lines(
    ctx: CommandContext, raw_lines: list[dict[str, Any]], wo: WorkOrderRow
) -> list[IssueLineRow]:
    materials = materials_by_id(ctx, wo)
    out: list[IssueLineRow] = []
    for raw in raw_lines:
        dl.only_keys(raw, LINE_KEYS)
        material = material_of(materials, raw.get("wo_material_id"))
        item = item_of(ctx, material)
        out.append(
            IssueLineRow(
                workspace_id=wo.workspace_id,
                doc_id=uuid.uuid4(),
                line_no=0,
                wo_material_id=material.id,
                item_id=item.id,
                qty=dl.qty(raw.get("qty"), item),
                lot_id=lots.outbound_lot(ctx, item, raw),
            )
        )
    return out


def _prefill(ctx: CommandContext, wo: WorkOrderRow) -> list[IssueLineRow]:
    """每項非倒扣料的 `max(應領 − (已領 − 已退), 0)`，大於 0 的才帶入。

    都已領足時（例如報廢後要補領）改為帶入每項非倒扣料的應領量，由使用者改成要補領的數量；
    過帳時會超領，必須填超領原因。沒有非倒扣料的工單帶入全部用料的應領量。
    委外工單（發料到協力廠；用料一律倒扣）帶入每項用料的 `max(應領 − 已發, 0)`，
    都發足時帶入應領量。"""
    rows = work_orders.materials_of(ctx, wo)
    manual = rows if wo.subcontract else [m for m in rows if not m.backflush]
    left = work_orders.unsent if wo.subcontract else work_orders.outstanding
    picks = [(m, left(m)) for m in manual]
    picks = [(m, q) for m, q in picks if q > 0]
    if not picks:
        picks = [(m, Decimal(m.required_qty)) for m in (manual or rows)]
        picks = [(m, q) for m, q in picks if q > 0]
    if not picks:
        raise dl.payload_invalid("這張工單沒有可以領料的用料")
    return [
        IssueLineRow(
            workspace_id=wo.workspace_id,
            doc_id=uuid.uuid4(),
            line_no=0,
            wo_material_id=m.id,
            item_id=m.item_id,
            qty=q,
        )
        for m, q in picks
    ]


# --- 命令 -------------------------------------------------------------------------------


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, CREATE_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    wo = work_order_of(ctx, body)
    work_orders.require_open(wo, "領料")
    house = (
        dl.warehouse(ctx, body["warehouse_id"])
        if body.get("warehouse_id") not in (None, "")
        else dl.warehouse(ctx, wo.issue_warehouse_id)
    )
    _check_source(wo, house)
    from_source = body.get("source_kind") not in (None, "")
    if body.get("lines") is None and from_source:
        rows = _prefill(ctx, wo)
    else:
        rows = _lines(ctx, dl.raw_lines(body), wo)
    doc = docs.new_doc(
        ctx,
        IssueRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        source_kind=SOURCE_KIND if from_source else None,
        source_id=wo.id if from_source else None,
        work_order_id=wo.id,
        warehouse_id=house.id,
        over_issue_reason=_reason(body),
    )
    ctx.db.add(doc)
    ctx.db.flush()
    docs.replace_lines(ctx, IssueLineRow, doc, rows)
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, HEADER_KEYS)
    doc = docs.load(ctx, IssueRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    wo = docs.load(ctx, WorkOrderRow, doc.work_order_id)
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "warehouse_id" in body:
        value = body.get("warehouse_id")
        house = dl.warehouse(ctx, value if value not in (None, "") else wo.issue_warehouse_id)
        _check_source(wo, house)
        doc.warehouse_id = house.id
    if "over_issue_reason" in body:
        doc.over_issue_reason = _reason(body)
    if "lines" in body:
        docs.replace_lines(ctx, IssueLineRow, doc, _lines(ctx, dl.raw_lines(body), wo))
    docs.touch(ctx, doc)
    return str(doc.id)


def _check_source(wo: WorkOrderRow, house: WarehouseRow) -> None:
    """發料到協力廠要從自家倉發出：發料倉是協力廠倉時 422 payload_invalid（同一倉一出一入會
    互相抵銷，帳上記了已發卻沒有材料真的移動）。"""
    if wo.subcontract and house.kind == subcontract.WAREHOUSE_KIND:
        raise dl.payload_invalid(
            f"發料倉不能是協力廠倉『{house.name}』，請選擇自家的倉庫發料到協力廠"
        )


def _over_issue(
    ctx: CommandContext, doc: IssueRow, materials: dict[uuid.UUID, WoMaterialRow]
) -> None:
    """過帳後 `已領 − 已退 > 應領` 而沒有填超領原因時 422 issue_reason_required。"""
    if doc.over_issue_reason:
        return
    for m in materials.values():
        over = Decimal(m.issued_qty) - Decimal(m.returned_qty) - Decimal(m.required_qty)
        if over <= 0:
            continue
        item = item_of(ctx, m)
        raise Problem(
            422,
            "issue_reason_required",
            f"這張領料單會超領 {item.name} {format_qty(over)} {item.stock_unit}，"
            "請填寫超領原因，例如報廢或試做",
            detail={"item_id": str(item.id), "over_qty": format_qty(over)},
        )


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, IssueRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    wo = docs.load(ctx, WorkOrderRow, doc.work_order_id)
    work_orders.require_open(wo, "領料")
    _check_source(wo, dl.warehouse(ctx, doc.warehouse_id))
    company = ctx.require_workspace()
    rows = dl.lines_of(ctx, IssueLineRow, doc)
    if not rows:
        raise dl.payload_invalid("領料單沒有明細")
    lock_materials(ctx, {r.wo_material_id for r in rows}, company.id)
    materials = materials_by_id(ctx, wo)
    touched: dict[uuid.UUID, WoMaterialRow] = {}
    for line in rows:
        material = material_of(materials, line.wo_material_id)
        if wo.subcontract:
            material.sent_qty = Decimal(material.sent_qty) + Decimal(line.qty)
        else:
            material.issued_qty = Decimal(material.issued_qty) + Decimal(line.qty)
        touched[material.id] = material
    if not wo.subcontract:
        _over_issue(ctx, doc, touched)
    target = subcontract.warehouse_of(ctx, wo) if wo.subcontract else None
    # 逐列寫入：同一項材料出現在多列時，後面的列以前面列扣過之後的餘額選批號
    for line in rows:
        item = dl.any_item(ctx, line.item_id)
        if line.lot_id is not None or not item.lot_tracked:
            picks = [(line.lot_id, Decimal(line.qty))]
        else:
            picks = lots.pick_fefo(ctx.db, company.id, item.id, doc.warehouse_id, line.qty)
        ledger.post_moves(ctx, _moves(doc, line, picks, target))
    for material in touched.values():
        ctx.db.add(material)
    work_orders.mark_started(ctx, wo)
    docs.mark_posted(ctx, doc)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def _moves(
    doc: IssueRow,
    line: IssueLineRow,
    picks: list[tuple[uuid.UUID | None, Decimal]],
    target: uuid.UUID | None,
) -> list[ledger.MoveIn]:
    """一般工單：領料倉 `issue`（負）。委外工單（`target` 是協力廠倉）：領料倉 `subcontract_out`
    （負）與協力廠倉 `subcontract_in`（正），批號相同。"""

    def move(warehouse_id: uuid.UUID, qty: Decimal, kind: str, lot_id: uuid.UUID | None):
        return ledger.MoveIn(
            item_id=line.item_id,
            warehouse_id=warehouse_id,
            qty=qty,
            move_kind=kind,
            doc_kind=KIND,
            doc_id=doc.id,
            doc_line_id=line.id,
            doc_date=doc.doc_date,
            lot_id=lot_id,
        )

    if target is None:
        return [move(doc.warehouse_id, -q, "issue", lot_id) for lot_id, q in picks]
    out: list[ledger.MoveIn] = []
    for lot_id, q in picks:
        out.append(move(doc.warehouse_id, -q, "subcontract_out", lot_id))
        out.append(move(target, q, "subcontract_in", lot_id))
    return out


def _closed_blockers(ctx: CommandContext, doc: Any, label: str) -> list[docs.VoidBlocker]:
    if doc.status != docs.POSTED:
        return []
    wo = ctx.db.get(WorkOrderRow, {"workspace_id": doc.workspace_id, "id": doc.work_order_id})
    if wo is not None and wo.status == work_orders.CLOSED:
        return [docs.VoidBlocker(f"工單 {wo.doc_no} 已經結案，不能作廢這張{label}")]
    return []


def _returned_blockers(
    rows: list[IssueLineRow], materials: dict[uuid.UUID, WoMaterialRow]
) -> list[docs.VoidBlocker]:
    """作廢已過帳的領料單會讓某項材料的已領少於已退時，不能作廢（請先作廢退料單）。"""
    return returned_blockers(_taken_by(rows), materials, "領料單")


USED_REASON = "完工入庫已用到這些材料，請先作廢完工入庫單"


def _taken_by(rows: list[IssueLineRow]) -> dict[uuid.UUID, Decimal]:
    taken: dict[uuid.UUID, Decimal] = {}
    for r in rows:
        taken[r.wo_material_id] = taken.get(r.wo_material_id, Decimal(0)) + Decimal(r.qty)
    return taken


def _consumption_blockers(
    ctx: CommandContext,
    wo: WorkOrderRow,
    rows: list[IssueLineRow],
    materials: dict[uuid.UUID, WoMaterialRow],
) -> list[docs.VoidBlocker]:
    """一般工單的已過帳領料單：扣回這張單之後，任一項材料的 `已領 − 已退` 少於累計完工量的
    應耗用量（`boms.need(完工數量)`）時，表示已過帳的完工入庫用到了這些材料，不能作廢。"""
    done = Decimal(wo.completed_qty)
    if done <= 0:
        return []
    for material_id, qty in _taken_by(rows).items():
        m = materials.get(material_id)
        if m is None:
            continue
        used = boms.need(
            done,
            Decimal(m.line_qty),
            Decimal(m.base_qty),
            Decimal(m.scrap_pct),
            item_of(ctx, m).allow_fraction,
        )
        if Decimal(m.issued_qty) - qty - Decimal(m.returned_qty) < used:
            return [docs.VoidBlocker(USED_REASON)]
    return []


def returned_blockers(
    taken: dict[uuid.UUID, Decimal], materials: dict[uuid.UUID, WoMaterialRow], label: str
) -> list[docs.VoidBlocker]:
    """扣回 `taken`（用料 id → 這張單領出的量）會讓某項材料的已領少於已退時，不能作廢
    這張 `label`（領料單、完工入庫單的倒扣料共用）。"""
    for material_id, qty in taken.items():
        m = materials.get(material_id)
        if m is not None and Decimal(m.issued_qty) - qty < Decimal(m.returned_qty):
            return [docs.VoidBlocker(f"這張{label}的材料已經有退料，請先作廢退料單再作廢{label}")]
    return []


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, IssueRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        date_guard.check(ctx, doc.doc_date, KIND)
        wo = docs.load(ctx, WorkOrderRow, doc.work_order_id)
        work_orders.require_not_closed(wo, "作廢領料單")
        rows = dl.lines_of(ctx, IssueLineRow, doc)
        company = ctx.require_workspace()
        lock_materials(ctx, {r.wo_material_id for r in rows}, company.id)
        materials = materials_by_id(ctx, wo)
        if wo.subcontract:
            docs.ensure_voidable(_consumed_blockers(ctx, doc))
        else:
            docs.ensure_voidable(_returned_blockers(rows, materials))
            docs.ensure_voidable(_consumption_blockers(ctx, wo, rows, materials))
        for line in rows:
            material = material_of(materials, line.wo_material_id)
            if wo.subcontract:
                material.sent_qty = Decimal(material.sent_qty) - Decimal(line.qty)
            else:
                material.issued_qty = Decimal(material.issued_qty) - Decimal(line.qty)
            ctx.db.add(material)
        ledger.reverse_moves(ctx, KIND, doc.id)
    docs.mark_voided(ctx, doc, reason)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


# --- 輸出（退料單共用） -------------------------------------------------------------------


def wo_flow(wo: WorkOrderRow | None, doc: Any, label: str) -> list[dict[str, Any]]:
    flow: list[dict[str, Any]] = []
    if wo is not None:
        flow.append(
            {
                "kind": work_orders.KIND,
                "id": str(wo.id),
                "doc_no": wo.doc_no,
                "label": "工單",
                "state": "done",
                "progress": None,
            }
        )
    flow.append(
        {
            "kind": docs.table_of(doc).kind,
            "id": str(doc.id),
            "doc_no": doc.doc_no,
            "label": label,
            "state": "done" if doc.status == docs.POSTED else "pending",
            "progress": None,
        }
    )
    return flow


def line_out(r: Any, names: dl.Names, lot_no: str | None) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "line_no": r.line_no,
        "wo_material_id": str(r.wo_material_id),
        **names.item(r.item_id),
        "qty": dl.fmt(Decimal(r.qty)),
        "lot_id": str(r.lot_id) if r.lot_id else None,
        "lot_no": lot_no,
    }


def header_fields(doc: Any, wo: WorkOrderRow | None, names: dl.Names) -> dict[str, Any]:
    return {
        "work_order_id": str(doc.work_order_id),
        "work_order_no": wo.doc_no if wo is not None else None,
        "warehouse_id": str(doc.warehouse_id),
        "warehouse_name": names.warehouse_name(doc.warehouse_id),
    }


def void_state(
    ctx: CommandContext,
    doc: Any,
    label: str,
    extra: list[docs.VoidBlocker] | None = None,
) -> dict[str, Any]:
    """`extra` 是單據自己的阻擋原因（例如領料單已有退料）。"""
    allowed = doc.status in (docs.DRAFT, docs.POSTED)
    blockers = [*_closed_blockers(ctx, doc, label), *(extra or [])] if allowed else []
    return docs.void_out(blockers, allowed_status=allowed)


def summary_of(ctx: CommandContext, doc: Any) -> dict[str, Any]:
    wo = ctx.db.get(WorkOrderRow, {"workspace_id": doc.workspace_id, "id": doc.work_order_id})
    data = dl.summary(doc, wo.doc_no if wo is not None else None)
    data["work_order_id"] = str(doc.work_order_id)
    data["work_order_no"] = wo.doc_no if wo is not None else None
    return data


def out(ctx: CommandContext, doc: IssueRow) -> dict[str, Any]:
    rows = dl.lines_of(ctx, IssueLineRow, doc)
    wo = ctx.db.get(WorkOrderRow, {"workspace_id": doc.workspace_id, "id": doc.work_order_id})
    names = dl.Names(ctx).load(
        {r.item_id for r in rows},
        {doc.warehouse_id},
        {r.lot_id for r in rows if r.lot_id is not None},
    )
    sending = wo is not None and wo.subcontract
    data = docs.header_out(
        doc,
        lines=[line_out(r, names, names.lot_no(r.lot_id)) for r in rows],
        flow=wo_flow(wo, doc, SEND_LABEL if sending else "領料單"),
        void=void_state(ctx, doc, "領料單", _issue_blockers(ctx, doc, wo, rows)),
        next_action=dl.next_post(doc, "確認發料到協力廠" if sending else "確認領料"),
    )
    data.update(header_fields(doc, wo, names))
    data["over_issue_reason"] = doc.over_issue_reason
    data["subcontract"] = sending
    return data


def _issue_blockers(
    ctx: CommandContext, doc: IssueRow, wo: WorkOrderRow | None, rows: list[IssueLineRow]
) -> list[docs.VoidBlocker]:
    if doc.status != docs.POSTED or wo is None:
        return []
    if wo.subcontract:
        return _consumed_blockers(ctx, doc)
    materials = materials_by_id(ctx, wo)
    return [
        *_returned_blockers(rows, materials),
        *_consumption_blockers(ctx, wo, rows, materials),
    ][:1]


def _consumed_blockers(ctx: CommandContext, doc: IssueRow) -> list[docs.VoidBlocker]:
    """已過帳的發料到協力廠：協力廠倉的該項材料（同一批號）在庫少於這張單發進去的量時，
    表示已被完工入庫倒扣，不能作廢（請先作廢完工入庫單）。"""
    sent: dict[tuple[uuid.UUID, uuid.UUID, uuid.UUID | None], Decimal] = {}
    for m in ledger.reversible_moves(ctx.db, doc.workspace_id, KIND, doc.id):
        if m.move_kind == "subcontract_in":
            key = (m.item_id, m.warehouse_id, m.lot_id)
            sent[key] = sent.get(key, Decimal(0)) + Decimal(m.qty)
    for (item_id, house, lot_id), qty in sent.items():
        if ledger.on_hand(ctx.db, doc.workspace_id, item_id, house, lot_id) < qty:
            return [docs.VoidBlocker(CONSUMED_REASON)]
    return []


def summary(ctx: CommandContext, doc: IssueRow) -> dict[str, Any]:
    return summary_of(ctx, doc)
