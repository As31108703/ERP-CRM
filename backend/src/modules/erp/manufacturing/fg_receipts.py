"""完工入庫單（`FG`／`mfg_fg_receipt`，子專案 2 §5.9）：做好的主件入庫，並自動扣倒扣料。

- 表頭（沒有明細表；一張只入一個工單的主件）：`work_order_id`（公司內的工單，否則 404
  `doc_missing`）、`qty`、`labor_hours`（可空，`>= 0`、最多 2 位小數，否則 422
  `quantity_invalid`）、`warehouse_id`（預設工單的入庫倉）、`lot_no`、`expiry_date`；
  委外工單另有加工費 `fee_net`、`fee_tax_type`、`supplier_invoice_no`、`supplier_invoice_date`
  （見 `subcontract.apply_fee`；非委外工單帶這些值 422 `payload_invalid`）。建立、修改時帶了
  加工費的值，或過帳一張已填加工費的單據，都要有 `purchasing:write`
  （否則 403 `permission_denied`）。
- 由 `{source_kind: "mfg_work_order", source_id}` 建立時，沒帶 `qty` 就帶入
  `max(計畫 − 已完工, 0)`（草稿可以是 0，過帳時必須大於 0）。
- 過帳（同一交易）：工單必須是已下達、生產中或已完工（否則 409 `doc_status`）；主件批號依
  `lots.resolve_lot`（批號商品沒填 422 `lot_required`）；寫 `fg_receipt` 異動（正數量）；
  每項倒扣料以 `backflush.amount` 算出本次倒扣量，大於 0 時從工單的領料倉（委外工單是供應商的
  協力廠倉，不足時訊息另附「請先把材料發到協力廠」）依先到期先出
  （`lots.pick_fefo`）寫 `issue` 異動（`doc_line_id` 是 `mfg_wo_material.id`）並加 `issued_qty`；
  加上工單的完工數量，累計達計畫數量時工單自動完工；超過計畫數量時寫入回應帶
  `warnings: [{code: "over_completion", label}]`，仍可過帳；庫存不足 409 `stock_insufficient`。
- 作廢：已過帳的要月份未結算、工單不是已結案；反向所有異動（含倒扣料；成品已被用掉而會
  變成負庫存時 409 `stock_insufficient`），扣回 `issued_qty` 與完工數量，自動
  完工的工單累計不足時改回生產中（`work_orders.remove_completed`）。倒扣的材料之後已有退料、
  扣回會讓已領少於已退時不能作廢（409 `doc_has_downstream`，請先作廢退料單）。
- 單據輸出的 `lines` 是本單倒扣的材料 `[{item_id, code, name, qty, unit, lot_no}]`（唯讀）。
- 委外加工費：過帳時已填的寫一筆 `purchasing.subcontract_fee_posted`；過帳時沒填的之後以
  `fg_receipt.set_subcontract_fee {fee_net, fee_tax_type, supplier_invoice_no?,
  supplier_invoice_date?}`（`purchasing:write`）補填，只限已過帳且尚未填（否則 409 `doc_status`），
  經 `date_guard.check(完工入庫的單據日期)`，同樣寫一筆事件；單據輸出的 `secondary_actions` 只在
  這時帶這個動作。作廢已填加工費的單據寫一筆反向事件。
- 建立、過帳、作廢都經 `date_guard.check`；過帳與作廢最後寫 `inventory.available_changed`；
  除了委外加工費事件，不寫任何會計事件。
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.common import docs, notices
from src.modules.erp.common.qty import format_qty, parse_qty
from src.modules.erp.inventory import availability, ledger, lots
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import MoveRow
from src.modules.erp.manufacturing import backflush, issues, subcontract, work_orders
from src.modules.erp.manufacturing.wo_entity import FgReceiptRow, WoMaterialRow, WorkOrderRow
from src.platform import audit
from src.platform.context import CommandContext
from src.platform.records import scoped_get

KIND = "mfg_fg_receipt"
PREFIX = "fg_receipt"
LABEL = "完工入庫單"
FEE_LABEL = "填寫委外加工費"
SOURCE_KIND = work_orders.KIND
HOURS_PLACES = Decimal("0.01")
HOURS_MAX = Decimal(10) ** 8  # NUMERIC(10,2)
HEADER_KEYS = {
    "doc_date",
    "notes",
    "qty",
    "labor_hours",
    "warehouse_id",
    "lot_no",
    "expiry_date",
    *subcontract.FEE_KEYS,
}
CREATE_KEYS = HEADER_KEYS | {"work_order_id", "source_kind", "source_id"}

docs.register_doc_table(KIND, FgReceiptRow, code="FG", label=LABEL, action_prefix=PREFIX)
audit.register_table(
    KIND,
    (
        "doc_date",
        "status",
        "notes",
        "work_order_id",
        "qty",
        "labor_hours",
        "warehouse_id",
        "lot_no",
        "expiry_date",
        "lot_id",
        "fee_net",
        "fee_tax_type",
        "supplier_invoice_no",
        "supplier_invoice_date",
    ),
)


# --- 解析 -------------------------------------------------------------------------------


def _hours(value: object) -> Decimal | None:
    """工時（小時）：空白為 None；`>= 0`、最多 2 位小數，否則 422 quantity_invalid。"""
    if value in (None, ""):
        return None
    hours = parse_qty(value, allow_fraction=True, allow_zero=True, field="labor_hours")
    if hours != hours.quantize(HOURS_PLACES) or hours >= HOURS_MAX:
        raise Problem(
            422,
            "quantity_invalid",
            "工時要填 0 以上的數字，最多 2 位小數",
            detail={"field": "labor_hours"},
        )
    return hours.quantize(HOURS_PLACES)


def _qty(value: object, item: ItemRow) -> Decimal:
    return parse_qty(value, allow_fraction=item.allow_fraction, field="qty")


def _remaining(wo: WorkOrderRow) -> Decimal:
    return max(Decimal(wo.planned_qty) - Decimal(wo.completed_qty), Decimal(0))


def _fee_fields(
    ctx: CommandContext, doc: FgReceiptRow, wo: WorkOrderRow, body: dict[str, Any]
) -> None:
    """委外工單的加工費欄位；非委外工單帶了值 422 payload_invalid；填值要有採購寫入權限
    （否則 403 permission_denied）。"""
    if not wo.subcontract:
        if subcontract.has_fee_values(body):
            raise subcontract.not_subcontract()
        return
    if subcontract.has_fee_values(body):
        subcontract.require_fee_permission(ctx)
    subcontract.apply_fee(doc, body)


def _lot_fields(doc: FgReceiptRow, body: dict[str, Any]) -> None:
    if "lot_no" in body:
        doc.lot_no = lots.clean_lot_no(body.get("lot_no"))
    if "expiry_date" in body:
        doc.expiry_date = dl.optional_date(body.get("expiry_date"), "有效日期")


# --- 命令 -------------------------------------------------------------------------------


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    dl.only_keys(body, CREATE_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    wo = issues.work_order_of(ctx, body)
    work_orders.require_open(wo, "完工入庫")
    item = dl.any_item(ctx, wo.item_id)
    from_source = body.get("source_kind") not in (None, "")
    if body.get("qty") in (None, ""):
        if not from_source:
            raise dl.payload_invalid("請填寫完工數量")
        qty = _remaining(wo)
    else:
        qty = _qty(body["qty"], item)
    house = dl.warehouse(
        ctx,
        body["warehouse_id"] if body.get("warehouse_id") not in (None, "") else wo.fg_warehouse_id,
    )
    doc = docs.new_doc(
        ctx,
        FgReceiptRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        source_kind=SOURCE_KIND if from_source else None,
        source_id=wo.id if from_source else None,
        work_order_id=wo.id,
        qty=qty,
        labor_hours=_hours(body.get("labor_hours")),
        warehouse_id=house.id,
    )
    _lot_fields(doc, body)
    _fee_fields(ctx, doc, wo, body)
    ctx.db.add(doc)
    ctx.db.flush()
    return str(doc.id)


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, HEADER_KEYS)
    doc = docs.load(ctx, FgReceiptRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="修改")
    wo = docs.load(ctx, WorkOrderRow, doc.work_order_id)
    if "doc_date" in body:
        doc.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND)
    if "notes" in body:
        doc.notes = dl.notes(body)
    if "qty" in body:
        doc.qty = _qty(body.get("qty"), dl.any_item(ctx, wo.item_id))
    if "labor_hours" in body:
        doc.labor_hours = _hours(body.get("labor_hours"))
    if "warehouse_id" in body:
        value = body.get("warehouse_id")
        doc.warehouse_id = dl.warehouse(
            ctx, value if value not in (None, "") else wo.fg_warehouse_id
        ).id
    _lot_fields(doc, body)
    _fee_fields(ctx, doc, wo, body)
    docs.touch(ctx, doc)
    return str(doc.id)


def _lock_work_order(ctx: CommandContext, doc: FgReceiptRow) -> WorkOrderRow:
    """過帳與作廢要更新完工數量：鎖住工單列（公司列鎖之外的保障）。"""
    wo = scoped_get(ctx.db, WorkOrderRow, doc.workspace_id, doc.work_order_id, lock=True)
    if wo is None:
        raise docs.doc_missing()
    return wo


def _backflush(
    ctx: CommandContext, doc: FgReceiptRow, wo: WorkOrderRow, output_cum_after: Decimal
) -> None:
    """每項倒扣料扣到累計完工量的應耗用量（`backflush.amount`），從工單的領料倉（委外工單是
    協力廠倉）先到期先出。"""
    company_id = doc.workspace_id
    house = subcontract.warehouse_of(ctx, wo) if wo.subcontract else wo.issue_warehouse_id
    # 先鎖住工單的用料列再讀取累計量（與領料單作廢相同順序），不用鎖之前讀到的舊值
    ids = set(
        ctx.db.execute(
            select(WoMaterialRow.id).where(
                WoMaterialRow.workspace_id == company_id, WoMaterialRow.work_order_id == wo.id
            )
        ).scalars()
    )
    issues.lock_materials(ctx, ids, company_id)
    rows = [m for m in work_orders.materials_of(ctx, wo) if m.backflush]
    for m in rows:
        item = dl.any_item(ctx, m.item_id)
        qty = backflush.amount(output_cum_after, m, item.allow_fraction)
        if qty <= 0:
            continue
        try:
            if item.lot_tracked:
                picks = lots.pick_fefo(ctx.db, company_id, item.id, house, qty)
            else:
                picks = [(None, qty)]
            ledger.post_moves(
                ctx,
                [
                    ledger.MoveIn(
                        item_id=item.id,
                        warehouse_id=house,
                        qty=-q,
                        move_kind="issue",
                        doc_kind=KIND,
                        doc_id=doc.id,
                        doc_line_id=m.id,
                        doc_date=doc.doc_date,
                        lot_id=lot_id,
                    )
                    for lot_id, q in picks
                ],
            )
        except Problem as problem:
            if not wo.subcontract:
                raise
            raise subcontract.with_send_hint(problem) from None
        m.issued_qty = Decimal(m.issued_qty) + qty
        ctx.db.add(m)


def _over_completion(wo: WorkOrderRow, item: ItemRow) -> dict[str, Any]:
    done, planned = format_qty(Decimal(wo.completed_qty)), format_qty(Decimal(wo.planned_qty))
    unit = item.stock_unit
    return notices.warning(
        notices.OVER_COMPLETION,
        f"工單 {wo.doc_no} 累計完工 {done} {unit}，超過計畫數量 {planned} {unit}，仍可入庫。",
        work_order_id=str(wo.id),
        completed_qty=done,
        planned_qty=planned,
    )


def post(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    dl.only_keys(body, set())
    doc = docs.load(ctx, FgReceiptRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, verb="過帳")
    date_guard.check(ctx, doc.doc_date, KIND)
    wo = _lock_work_order(ctx, doc)
    work_orders.require_open(wo, "完工入庫")
    if wo.subcontract and doc.fee_net is not None:
        subcontract.require_fee_permission(ctx)
    if Decimal(doc.qty) <= 0:
        raise Problem(
            422, "quantity_invalid", "請填寫這次完工的數量（大於 0）", detail={"field": "qty"}
        )
    dl.warehouse(ctx, doc.warehouse_id)
    item = dl.any_item(ctx, wo.item_id)
    doc.lot_id = lots.resolve_lot(ctx, item, doc.lot_no, doc.expiry_date, doc.doc_date)
    if doc.lot_id is not None:
        doc.lot_no = lots.get_lot(ctx, item, doc.lot_id).lot_no
    ledger.post_moves(
        ctx,
        [
            ledger.MoveIn(
                item_id=item.id,
                warehouse_id=doc.warehouse_id,
                qty=Decimal(doc.qty),
                move_kind="fg_receipt",
                doc_kind=KIND,
                doc_id=doc.id,
                doc_line_id=None,
                doc_date=doc.doc_date,
                lot_id=doc.lot_id,
            )
        ],
    )
    _backflush(ctx, doc, wo, Decimal(wo.completed_qty) + Decimal(doc.qty))
    if work_orders.add_completed(ctx, wo, Decimal(doc.qty), doc.doc_date):
        notices.add(ctx, _over_completion(wo, item))
    docs.mark_posted(ctx, doc)
    if wo.subcontract and doc.fee_net is not None:
        subcontract.emit_fee(ctx, doc, wo)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


def _fee_missing(doc: FgReceiptRow, wo: WorkOrderRow | None) -> bool:
    """可以補填加工費：已過帳的委外完工入庫單，還沒填加工費。"""
    return wo is not None and wo.subcontract and doc.status == docs.POSTED and doc.fee_net is None


def set_subcontract_fee(
    ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int
) -> str:
    """`fg_receipt.set_subcontract_fee {fee_net, fee_tax_type, supplier_invoice_no?,
    supplier_invoice_date?}`：補填已過帳委外完工入庫單的加工費，寫一筆加工費事件。"""
    dl.only_keys(body, set(subcontract.FEE_KEYS))
    doc = docs.load(ctx, FgReceiptRow, doc_id, expect_version=version)
    wo = docs.load(ctx, WorkOrderRow, doc.work_order_id)
    if not wo.subcontract:
        raise subcontract.not_subcontract()
    docs.require_status(doc, docs.POSTED, verb="填寫委外加工費")
    if doc.fee_net is not None:
        raise Problem(
            409,
            "doc_status",
            "這張完工入庫單已經填過委外加工費，不能再填；金額有誤時請作廢這張單據後重新入庫",
            detail={"status": doc.status},
        )
    date_guard.check(ctx, doc.doc_date, KIND)
    if body.get("fee_net") in (None, ""):
        raise Problem(
            422, "payload_invalid", "請填寫加工費（元，未稅）", detail={"field": "fee_net"}
        )
    subcontract.apply_fee(doc, body)
    docs.touch(ctx, doc)
    ctx.db.flush()
    subcontract.emit_fee(ctx, doc, wo)
    return str(doc.id)


def _backflushed(ctx: CommandContext, doc: FgReceiptRow) -> list[MoveRow]:
    """這張單過帳時寫的倒扣料異動（原異動，不含作廢的反向異動），依 id。"""
    stmt = (
        select(MoveRow)
        .where(MoveRow.workspace_id == doc.workspace_id)
        .where(MoveRow.doc_kind == KIND, MoveRow.doc_id == doc.id)
        .where(MoveRow.move_kind == "issue")
        .where(MoveRow.reverses_move_id.is_(None))  # type: ignore[union-attr]
        .order_by(MoveRow.id)  # type: ignore[arg-type]
    )
    return list(ctx.db.execute(stmt).scalars())


def _taken(moves: list[MoveRow]) -> dict[uuid.UUID, Decimal]:
    """用料 id → 這張單倒扣的量（正數）。"""
    out: dict[uuid.UUID, Decimal] = {}
    for m in moves:
        if m.doc_line_id is not None:
            out[m.doc_line_id] = out.get(m.doc_line_id, Decimal(0)) - Decimal(m.qty)
    return out


def _materials(ctx: CommandContext, wo: WorkOrderRow) -> dict[uuid.UUID, WoMaterialRow]:
    return issues.materials_by_id(ctx, wo)


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    reason = dl.void_reason(body)
    doc = docs.load(ctx, FgReceiptRow, doc_id, expect_version=version)
    docs.require_status(doc, docs.DRAFT, docs.POSTED, verb="作廢")
    if doc.status == docs.POSTED:
        date_guard.check(ctx, doc.doc_date, KIND)
        wo = _lock_work_order(ctx, doc)
        if wo.status == work_orders.CLOSED:
            work_orders.require_open(wo, f"作廢{LABEL}")
        taken = _taken(_backflushed(ctx, doc))
        issues.lock_materials(ctx, set(taken), doc.workspace_id)
        materials = _materials(ctx, wo)
        docs.ensure_voidable(issues.returned_blockers(taken, materials, LABEL))
        ledger.reverse_moves(ctx, KIND, doc.id)
        for material_id, qty in taken.items():
            m = materials[material_id]
            m.issued_qty = Decimal(m.issued_qty) - qty
            ctx.db.add(m)
        work_orders.remove_completed(ctx, wo, Decimal(doc.qty))
        if wo.subcontract:
            subcontract.reverse_fee(ctx, doc)
    docs.mark_voided(ctx, doc, reason)
    availability.emit_changed(ctx, dl.doc_ref(doc), occurred_on=doc.doc_date)
    return str(doc.id)


# --- 輸出 -------------------------------------------------------------------------------


def _lines(
    moves: list[MoveRow], materials: dict[uuid.UUID, WoMaterialRow], names: dl.Names
) -> list[dict[str, Any]]:
    """本單倒扣的材料，同一項材料、同一批號合成一列，依用料順序。"""
    grouped: dict[tuple[uuid.UUID, uuid.UUID | None], Decimal] = {}
    order: dict[tuple[uuid.UUID, uuid.UUID | None], tuple[int, int]] = {}
    for n, m in enumerate(moves):
        key = (m.item_id, m.lot_id)
        grouped[key] = grouped.get(key, Decimal(0)) - Decimal(m.qty)
        material = materials.get(m.doc_line_id) if m.doc_line_id is not None else None
        order.setdefault(key, (material.line_no if material is not None else 0, n))
    out = []
    for key in sorted(grouped, key=lambda k: order[k]):
        item_id, lot_id = key
        item = names.item(item_id)
        out.append(
            {
                "item_id": item["item_id"],
                "code": item["item_code"],
                "name": item["item_name"],
                "qty": dl.fmt(grouped[key]),
                "unit": item["unit"],
                "lot_no": names.lot_no(lot_id),
            }
        )
    return out


def _warnings(doc: FgReceiptRow, wo: WorkOrderRow | None, item: ItemRow | None) -> list[Any]:
    """草稿的數量會讓累計完工超過計畫數量時提醒（仍可過帳）。"""
    if doc.status != docs.DRAFT or wo is None or item is None:
        return []
    after = Decimal(wo.completed_qty) + Decimal(doc.qty)
    if after <= Decimal(wo.planned_qty):
        return []
    planned = format_qty(Decimal(wo.planned_qty))
    unit = item.stock_unit
    return [
        notices.warning(
            notices.OVER_COMPLETION,
            f"這張單過帳後工單 {wo.doc_no} 累計完工 {format_qty(after)} {unit}，"
            f"超過計畫數量 {planned} {unit}，仍可入庫。",
        )
    ]


def out(ctx: CommandContext, doc: FgReceiptRow) -> dict[str, Any]:
    wo = ctx.db.get(WorkOrderRow, {"workspace_id": doc.workspace_id, "id": doc.work_order_id})
    moves = _backflushed(ctx, doc)
    materials = _materials(ctx, wo) if wo is not None else {}
    item_ids = {m.item_id for m in moves} | ({wo.item_id} if wo is not None else set())
    names = dl.Names(ctx).load(
        item_ids, {doc.warehouse_id}, {m.lot_id for m in moves if m.lot_id is not None}
    )
    extra: list[docs.VoidBlocker] = []
    if doc.status == docs.POSTED:
        extra = issues.returned_blockers(_taken(moves), materials, LABEL)
    data = docs.header_out(
        doc,
        lines=_lines(moves, materials, names),
        flow=issues.wo_flow(wo, doc, LABEL),
        void=issues.void_state(ctx, doc, LABEL, extra),
        next_action=dl.next_post(doc, "確認完工入庫"),
    )
    data.update(issues.header_fields(doc, wo, names))
    main = names.item(wo.item_id) if wo is not None else None
    item_row = dl.any_item(ctx, wo.item_id) if wo is not None else None
    data.update(
        {
            "item_id": main["item_id"] if main else None,
            "item_code": main["item_code"] if main else None,
            "item_name": main["item_name"] if main else None,
            "unit": main["unit"] if main else None,
            "qty": dl.fmt(Decimal(doc.qty)),
            "labor_hours": dl.fmt(Decimal(doc.labor_hours))
            if doc.labor_hours is not None
            else None,
            "lot_no": doc.lot_no,
            "lot_id": str(doc.lot_id) if doc.lot_id else None,
            "expiry_date": doc.expiry_date.isoformat() if doc.expiry_date else None,
            "fee_net": doc.fee_net,
            "fee_tax_type": doc.fee_tax_type,
            "fee_tax": doc.fee_tax,
            "fee_total": doc.fee_total,
            "supplier_invoice_no": doc.supplier_invoice_no,
            "supplier_invoice_date": (
                doc.supplier_invoice_date.isoformat() if doc.supplier_invoice_date else None
            ),
            "secondary_actions": (
                [{"verb": "set_subcontract_fee", "label": FEE_LABEL}]
                if _fee_missing(doc, wo)
                else []
            ),
            "warnings": _warnings(doc, wo, item_row),
        }
    )
    return data


def summary(ctx: CommandContext, doc: FgReceiptRow) -> dict[str, Any]:
    data = issues.summary_of(ctx, doc)
    data["qty"] = dl.fmt(Decimal(doc.qty))
    return data
