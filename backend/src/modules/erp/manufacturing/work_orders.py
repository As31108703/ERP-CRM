"""工單（`WO`／`mfg_work_order`，子專案 2 §5.9）：生產多少、用哪些料，是領料、退料、完工入庫
與委外發料的承載單位。

- 主件只能是半成品或製成品（組合商品 409 `bundle_not_stocked`，其他 422 `payload_invalid`）。
- 用料（`mfg_wo_material`）：沒帶 `materials` 時從主件的使用中 BOM（或指定的 `bom_id`）複製，
  之後 BOM 改版不影響已開的工單；沒有使用中 BOM 又沒帶用料時 409 `bom_missing`。
  應領量 `required_qty` 一律由 `boms.need` 計算；委外工單的材料一律倒扣（`backflush`）。
- 狀態：`draft → released → in_progress → completed → closed`，另有 `voided`。第一筆領料或
  完工入庫過帳時 `released → in_progress`（`mark_started`）；完工入庫累計達計畫數量時自動
  `completed`（`add_completed`），作廢完工入庫單使自動完工的工單累計不足時改回 `in_progress`
  （`remove_completed`）；`closed`、`voided` 時領料、退料、
  完工入庫的建立與過帳一律 409 `doc_status`（`require_open`）。
- 作廢：只限沒有已過帳的下游單據（領料、退料、完工入庫、委外發料：凡是登記的單據表有
  `work_order_id` 欄位的都算），否則 409 `doc_has_downstream`，替代做法是這張工單的「結案」；
  作廢與結案時下游的草稿一併作廢（結案後草稿再也不能過帳）。取消委外時，用料的倒扣設定改回
  建立時的 BOM 版本。
- 工單本身不寫庫存異動，也不寫任何會計事件（製造成本只在成本結算時產生）。
- 單據日期檢查：建立、修改、作廢只檢查開帳日（`DATE_CHECKS`，比照訂單：不寫庫存也不寫會計的命令
  不受成本結算或總帳鎖定影響，所以已結算月份的工單草稿仍可作廢）。完工（`complete`）與結案
  （`close`）則對完工日、結案日做完整的 `date_guard.check`：`completed_on`、`closed_on` 是成本
  結算的輸入（工單何時完工、剩餘在製成本何時轉入損失），寫進已結算的月份會改變那個月的結果。
  同理，作廢完工入庫單使工單改回生產中、清除落在已結算月份的完工日時 409 `period_closed`
  （`remove_completed`）。
- 委外工單沒有退料：協力廠的剩料以調撥單從協力廠倉調回（見 `material_returns`），
  `create_actions` 不帶「退料」。
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, delete, func, select

from src.core.problem import Problem
from src.modules.erp import date_guard
from src.modules.erp.common import docs, master, routes
from src.modules.erp.common.qty import parse_qty
from src.modules.erp.inventory import bundles
from src.modules.erp.inventory import doc_lines as dl
from src.modules.erp.inventory.api import default_warehouse_id
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.inventory.ledger_entity import MoveRow
from src.modules.erp.manufacturing import boms, subcontract
from src.modules.erp.manufacturing.entity import MfgBomRow
from src.modules.erp.manufacturing.wo_entity import WoMaterialRow, WorkOrderRow
from src.modules.erp.purchasing import lines as pur_lines
from src.platform import audit
from src.platform.context import CommandContext

KIND = "mfg_work_order"
PREFIX = "work_order"
DRAFT = docs.DRAFT
RELEASED = "released"
IN_PROGRESS = "in_progress"
COMPLETED = "completed"
CLOSED = "closed"
VOIDED = docs.VOIDED
STATUS_LABELS = {
    RELEASED: "已下達",
    IN_PROGRESS: "生產中",
    COMPLETED: "已完工",
    CLOSED: "已結案",
}
# 可以領料、退料、完工入庫的狀態
OPEN = (RELEASED, IN_PROGRESS, COMPLETED)
# 建立、修改、作廢工單的單據日期檢查（工單不寫庫存也不寫會計）
DATE_CHECKS = frozenset({date_guard.OPENING_DATE})
SOURCE_KINDS = frozenset({"manual", "mfg_mrp_run", "sal_order"})
PARENT_TYPES = boms.PARENT_TYPES
MATERIAL_TYPES = bundles.STOCKED_TYPES
MATERIALS_MAX = boms.LINES_MAX
REASON_MAX = 200

HEADER_KEYS = {
    "doc_date",
    "notes",
    "planned_qty",
    "planned_start",
    "planned_end",
    "issue_warehouse_id",
    "fg_warehouse_id",
    "subcontract",
    "supplier_id",
    "subcontract_unit_price_minor",
    "materials",
}
CREATE_KEYS = HEADER_KEYS | {"item_id", "bom_id"}
MATERIAL_KEYS = {"item_id", "line_qty", "base_qty", "scrap_pct", "backflush", "notes"}

docs.register_doc_table(
    KIND, WorkOrderRow, code="WO", label="工單", action_prefix=PREFIX, status_labels=STATUS_LABELS
)
audit.register_table(
    KIND,
    (
        "doc_date",
        "status",
        "notes",
        "item_id",
        "bom_id",
        "planned_qty",
        "planned_start",
        "planned_end",
        "issue_warehouse_id",
        "fg_warehouse_id",
        "subcontract",
        "supplier_id",
        "subcontract_unit_price_minor",
        "completed_on",
        "closed_on",
        "complete_reason",
        "void_reason",
    ),
)
audit.register_table(
    WoMaterialRow.__tablename__,
    ("item_id", "line_qty", "base_qty", "scrap_pct", "backflush", "required_qty"),
)


# --- 錯誤 -------------------------------------------------------------------------------


def bom_missing(item: ItemRow) -> Problem:
    return Problem(
        409,
        "bom_missing",
        f"『{item.name}』還沒有啟用的 BOM。請先建立並啟用 BOM，或在工單上直接填用料",
        detail={"item_id": str(item.id)},
    )


def supplier_required() -> Problem:
    return Problem(422, "supplier_required", "委外加工的工單要選擇委外供應商")


def status_label(wo: WorkOrderRow) -> str:
    return docs.status_label(wo)


def require_open(wo: WorkOrderRow, verb: str) -> None:
    """工單必須是已下達、生產中或已完工，否則 409 doc_status，例如
    「工單 WO-202611-0003 目前是『已結案』，不能領料」。"""
    if wo.status not in OPEN:
        raise Problem(
            409,
            "doc_status",
            f"工單 {wo.doc_no} 目前是『{status_label(wo)}』，不能{verb}",
            detail={"status": wo.status, "work_order_id": str(wo.id)},
        )


def require_not_closed(wo: WorkOrderRow, verb: str) -> None:
    """作廢領料單、退料單、完工入庫單時工單不能是已結案（409 doc_status）。"""
    if wo.status == CLOSED:
        require_open(wo, verb)


def mark_started(ctx: CommandContext, wo: WorkOrderRow) -> None:
    """第一筆領料或完工入庫過帳：已下達的工單改為生產中。"""
    if wo.status == RELEASED:
        wo.status = IN_PROGRESS
        docs.touch(ctx, wo)


def add_completed(ctx: CommandContext, wo: WorkOrderRow, qty: Decimal, day: date) -> bool:
    """完工入庫過帳：加上完工數量；累計達計畫數量時已下達或生產中的工單自動完工
    （`completed_on = day`，沒有提前完工原因）。回傳累計是否超過計畫數量。"""
    if wo.status == RELEASED:
        wo.status = IN_PROGRESS
    wo.completed_qty = Decimal(wo.completed_qty) + qty
    if wo.status == IN_PROGRESS and Decimal(wo.completed_qty) >= Decimal(wo.planned_qty):
        wo.status = COMPLETED
        wo.completed_on = day
        wo.complete_reason = None
    docs.touch(ctx, wo)
    return Decimal(wo.completed_qty) > Decimal(wo.planned_qty)


def remove_completed(ctx: CommandContext, wo: WorkOrderRow, qty: Decimal, doc_kind: str) -> None:
    """完工入庫作廢：扣回完工數量；已完工、沒有提前完工原因（也就是自動完工的）而累計已不足
    計畫數量時，改回生產中並清除完工日（不論作廢的是不是讓它完工的那一張）。

    清除的完工日是成本結算的輸入：落在已結算（或總帳已鎖定）的月份時，以完工日跑完整的
    `date_guard.check`（409 `period_closed`），不讓已結算月份的結果無法重現。"""
    remaining = Decimal(wo.completed_qty) - qty
    if wo.status == COMPLETED and not wo.complete_reason and remaining < Decimal(wo.planned_qty):
        if wo.completed_on is not None:
            date_guard.check(ctx, wo.completed_on, doc_kind)
        wo.status = IN_PROGRESS
        wo.completed_on = None
    wo.completed_qty = remaining
    docs.touch(ctx, wo)


# --- 解析 -------------------------------------------------------------------------------


def _parent(ctx: CommandContext, value: object) -> ItemRow:
    item = dl.any_item(ctx, value)
    if item.item_type == "bundle":
        raise Problem(
            409,
            "bundle_not_stocked",
            f"『{item.name}』是組合商品，沒有自己的庫存，不能開工單。請改用半成品或製成品",
        )
    if item.archived_at is not None:
        raise Problem(409, "item_archived", f"『{item.name}』已封存，不能開新的工單")
    if item.item_type not in PARENT_TYPES:
        raise dl.payload_invalid(f"『{item.name}』不能開工單：主件只能是半成品或製成品")
    return item


def _bom(ctx: CommandContext, value: object, item: ItemRow) -> MfgBomRow:
    bom = boms.get_bom(ctx, value)
    if bom.item_id != item.id:
        raise dl.payload_invalid("指定的 BOM 不是這項主件的 BOM")
    if bom.status == boms.DRAFT:
        raise dl.payload_invalid("指定的 BOM 還是草稿，請先啟用，或改用其他版本")
    return bom


def _planned_qty(value: object, item: ItemRow) -> Decimal:
    return parse_qty(value, allow_fraction=item.allow_fraction, field="planned_qty")


def _dates(start: date | None, end: date | None) -> None:
    if start is not None and end is not None and end < start:
        raise dl.payload_invalid("預計完工日不能早於預計開工日")


def _price(value: object) -> int | None:
    if value in (None, ""):
        return None
    return master.int_value(
        value, "subcontract_unit_price_minor", min_=0, max_=2**63 - 1, code="payload_invalid"
    )


def _supplier(ctx: CommandContext, value: object, item: ItemRow) -> uuid.UUID:
    """委外供應商：有填用填的（`suppliers` 集合，否則 404 record_missing），沒填用商品的預設
    供應商；都沒有 422 supplier_required。"""
    if value in (None, ""):
        if item.default_supplier_id is None:
            raise supplier_required()
        value = item.default_supplier_id
    party, _profile = pur_lines.supplier(ctx, value)
    return party.id


def _material_item(ctx: CommandContext, value: object, parent: ItemRow) -> ItemRow:
    item = dl.stocked_item(ctx, value)
    if item.item_type not in MATERIAL_TYPES:
        raise dl.payload_invalid(f"『{item.name}』不能當用料：用料只能是有庫存的商品")
    if item.id == parent.id:
        raise dl.payload_invalid(f"『{item.name}』是主件本身，不能當自己的用料")
    return item


def _materials_from_body(
    ctx: CommandContext, raw: object, parent: ItemRow
) -> list[tuple[ItemRow, dict[str, Any]]]:
    if not isinstance(raw, list) or not 0 < len(raw) <= MATERIALS_MAX:
        raise dl.payload_invalid(f"用料至少一項、最多 {MATERIALS_MAX} 項")
    out: list[tuple[ItemRow, dict[str, Any]]] = []
    seen: set[uuid.UUID] = set()
    for line in raw:
        if not isinstance(line, dict) or not set(line) <= MATERIAL_KEYS:
            raise dl.payload_invalid("用料要有商品與用量")
        if "item_id" not in line or "line_qty" not in line:
            raise dl.payload_invalid("用料要有商品與用量")
        item = _material_item(ctx, line["item_id"], parent)
        if item.id in seen:
            raise dl.payload_invalid(f"『{item.name}』在用料中重複，同一項材料只能一列")
        seen.add(item.id)
        out.append(
            (
                item,
                {
                    "line_qty": parse_qty(
                        line["line_qty"], allow_fraction=item.allow_fraction, field="line_qty"
                    ),
                    "base_qty": parse_qty(
                        line.get("base_qty", "1"), allow_fraction=True, field="base_qty"
                    ),
                    "scrap_pct": boms.parse_scrap(line.get("scrap_pct")),
                    "backflush": (
                        master.bool_value(line["backflush"], "backflush")
                        if line.get("backflush") is not None
                        else True
                    ),
                    "notes": master.text_value(
                        line.get("notes"), field="notes", max_len=dl.NOTES_MAX
                    ),
                },
            )
        )
    return out


def _materials_from_bom(
    ctx: CommandContext, bom: MfgBomRow
) -> list[tuple[ItemRow, dict[str, Any]]]:
    company_id = bom.workspace_id
    rows = boms.bom_lines(ctx.db, company_id, bom.id)
    found = boms.items_by_id(ctx.db, company_id, {r.component_item_id for r in rows})
    return [
        (
            found[r.component_item_id],
            {
                "line_qty": Decimal(r.qty),
                "base_qty": Decimal(bom.base_qty),
                "scrap_pct": Decimal(r.scrap_pct),
                "backflush": r.backflush,
                "notes": r.notes,
            },
        )
        for r in rows
    ]


def materials_of(ctx: CommandContext, wo: WorkOrderRow) -> list[WoMaterialRow]:
    stmt = (
        select(WoMaterialRow)
        .where(WoMaterialRow.workspace_id == wo.workspace_id)
        .where(WoMaterialRow.work_order_id == wo.id)
        .order_by(WoMaterialRow.line_no)  # type: ignore[arg-type]
    )
    return list(ctx.db.execute(stmt).scalars())


def _replace_materials(
    ctx: CommandContext, wo: WorkOrderRow, rows: list[tuple[ItemRow, dict[str, Any]]]
) -> None:
    ctx.db.flush()
    ctx.db.execute(
        delete(WoMaterialRow)
        .where(WoMaterialRow.workspace_id == wo.workspace_id)
        .where(WoMaterialRow.work_order_id == wo.id)
        .execution_options(synchronize_session=False)
    )
    for n, (item, fields) in enumerate(rows, start=1):
        ctx.db.add(
            WoMaterialRow(
                workspace_id=wo.workspace_id,
                work_order_id=wo.id,
                line_no=n,
                item_id=item.id,
                **fields,
            )
        )
    ctx.db.flush()
    _refresh_required(ctx, wo)


def _refresh_required(ctx: CommandContext, wo: WorkOrderRow) -> None:
    """依計畫數量重算每項用料的應領量；委外工單的材料一律倒扣。"""
    rows = materials_of(ctx, wo)
    found = boms.items_by_id(ctx.db, wo.workspace_id, {r.item_id for r in rows})
    for r in rows:
        r.required_qty = boms.need(
            Decimal(wo.planned_qty),
            Decimal(r.line_qty),
            Decimal(r.base_qty),
            Decimal(r.scrap_pct),
            found[r.item_id].allow_fraction,
            field="planned_qty",
        )
        if wo.subcontract:
            r.backflush = True
        ctx.db.add(r)
    ctx.db.flush()


def _restore_backflush(ctx: CommandContext, wo: WorkOrderRow) -> None:
    """取消委外：用料的倒扣設定改回建立時的 BOM 版本（委外時一律倒扣）。直接填用料、
    沒有 BOM 的工單無從得知原本的設定，維持現狀。"""
    if wo.bom_id is None:
        return
    flags = {
        line.component_item_id: line.backflush
        for line in boms.bom_lines(ctx.db, wo.workspace_id, wo.bom_id)
    }
    for r in materials_of(ctx, wo):
        if r.item_id in flags:
            r.backflush = flags[r.item_id]
            ctx.db.add(r)
    ctx.db.flush()


# --- 建立與修改 -------------------------------------------------------------------------


def create_draft(
    ctx: CommandContext,
    *,
    item_id: uuid.UUID,
    planned_qty: Decimal,
    planned_start: date | None = None,
    planned_end: date | None = None,
    subcontract: bool | None = None,
    supplier_id: uuid.UUID | None = None,
    source_kind: str = "manual",
    source_id: uuid.UUID | None = None,
    materials: list[dict] | None = None,
) -> uuid.UUID:
    """工單草稿（`work_order.create` 與 MRP 轉單共用）；規則見模組說明。"""
    body: dict[str, Any] = {"item_id": item_id, "planned_qty": planned_qty}
    if planned_start is not None:
        body["planned_start"] = planned_start.isoformat()
    if planned_end is not None:
        body["planned_end"] = planned_end.isoformat()
    if subcontract is not None:
        body["subcontract"] = subcontract
    if supplier_id is not None:
        body["supplier_id"] = supplier_id
    if materials is not None:
        body["materials"] = materials
    return _create(ctx, body, source_kind=source_kind, source_id=source_id)


def _create(
    ctx: CommandContext,
    body: dict[str, Any],
    *,
    source_kind: str = "manual",
    source_id: uuid.UUID | None = None,
) -> uuid.UUID:
    if source_kind not in SOURCE_KINDS:
        raise ValueError(f"不認得的工單來源 {source_kind}")
    dl.only_keys(body, CREATE_KEYS)
    doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND, only=DATE_CHECKS)
    if body.get("item_id") in (None, ""):
        raise dl.payload_invalid("請選擇要生產的主件")
    item = _parent(ctx, body["item_id"])
    if "planned_qty" not in body:
        raise dl.payload_invalid("請填寫生產數量")
    planned_qty = _planned_qty(body["planned_qty"], item)
    start = dl.optional_date(body.get("planned_start"), "預計開工日")
    end = dl.optional_date(body.get("planned_end"), "預計完工日")
    _dates(start, end)
    company_id = ctx.require_workspace().id
    issue_house = _warehouse(ctx, body.get("issue_warehouse_id"))
    fg_house = _warehouse(ctx, body.get("fg_warehouse_id"))
    subcontract = (
        master.bool_value(body["subcontract"], "subcontract")
        if body.get("subcontract") is not None
        else item.replenish == "subcontract"
    )
    supplier_id = _supplier(ctx, body.get("supplier_id"), item) if subcontract else None
    price = _price(body.get("subcontract_unit_price_minor")) if subcontract else None
    bom: MfgBomRow | None = None
    if body.get("bom_id") not in (None, ""):
        bom = _bom(ctx, body["bom_id"], item)
    if body.get("materials") is not None:
        materials = _materials_from_body(ctx, body["materials"], item)
    else:
        bom = bom or boms.active_bom(ctx.db, company_id, item.id)
        if bom is None:
            raise bom_missing(item)
        materials = _materials_from_bom(ctx, bom)
    wo = docs.new_doc(
        ctx,
        WorkOrderRow,
        doc_date=doc_date,
        notes=dl.notes(body),
        source_kind=source_kind,
        source_id=source_id,
        item_id=item.id,
        bom_id=bom.id if bom is not None else None,
        planned_qty=planned_qty,
        completed_qty=Decimal(0),
        planned_start=start,
        planned_end=end,
        issue_warehouse_id=issue_house,
        fg_warehouse_id=fg_house,
        subcontract=subcontract,
        supplier_id=supplier_id,
        subcontract_unit_price_minor=price,
    )
    ctx.db.add(wo)
    ctx.db.flush()
    _replace_materials(ctx, wo, materials)
    return wo.id


def _warehouse(ctx: CommandContext, value: object) -> uuid.UUID:
    if value in (None, ""):
        return default_warehouse_id(ctx.db, ctx.require_workspace().id)
    return dl.warehouse(ctx, value).id


def create(ctx: CommandContext, body: dict[str, Any]) -> str:
    """`work_order.create`。"""
    return str(_create(ctx, body))


def update(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    """`work_order.update`：只限草稿；有 `materials` 時整份取代用料。"""
    dl.only_keys(body, HEADER_KEYS)
    wo = docs.load(ctx, WorkOrderRow, doc_id, expect_version=version)
    docs.require_status(wo, DRAFT, verb="修改")
    item = dl.any_item(ctx, wo.item_id)
    if "doc_date" in body:
        wo.doc_date = dl.doc_date(ctx, body.get("doc_date"), KIND, only=DATE_CHECKS)
    if "notes" in body:
        wo.notes = dl.notes(body)
    if "planned_qty" in body:
        wo.planned_qty = _planned_qty(body["planned_qty"], item)
    if "planned_start" in body:
        wo.planned_start = dl.optional_date(body.get("planned_start"), "預計開工日")
    if "planned_end" in body:
        wo.planned_end = dl.optional_date(body.get("planned_end"), "預計完工日")
    _dates(wo.planned_start, wo.planned_end)
    if "issue_warehouse_id" in body:
        wo.issue_warehouse_id = _warehouse(ctx, body.get("issue_warehouse_id"))
    if "fg_warehouse_id" in body:
        wo.fg_warehouse_id = _warehouse(ctx, body.get("fg_warehouse_id"))
    was_subcontract = wo.subcontract
    if body.get("subcontract") is not None:
        wo.subcontract = master.bool_value(body["subcontract"], "subcontract")
    if wo.subcontract:
        if "supplier_id" in body or wo.supplier_id is None:
            wo.supplier_id = _supplier(ctx, body.get("supplier_id"), item)
        if "subcontract_unit_price_minor" in body:
            wo.subcontract_unit_price_minor = _price(body.get("subcontract_unit_price_minor"))
    else:
        wo.supplier_id = None
        wo.subcontract_unit_price_minor = None
    if body.get("materials") is not None:
        _replace_materials(ctx, wo, _materials_from_body(ctx, body["materials"], item))
        wo.bom_id = None
    else:
        if was_subcontract and not wo.subcontract:
            _restore_backflush(ctx, wo)
        _refresh_required(ctx, wo)
    docs.touch(ctx, wo)
    return str(wo.id)


# --- 狀態轉換 ---------------------------------------------------------------------------


def release(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    """`work_order.release`：草稿 → 已下達；委外工單一併建立供應商的協力廠倉（已有時沿用）。"""
    dl.only_keys(body, set())
    wo = docs.load(ctx, WorkOrderRow, doc_id, expect_version=version)
    docs.require_status(wo, DRAFT, verb="下達")
    if not materials_of(ctx, wo):
        raise dl.payload_invalid("工單沒有用料，請先填寫用料")
    if wo.subcontract:
        assert wo.supplier_id is not None
        subcontract.ensure_warehouse(ctx, wo.supplier_id)
    wo.status = RELEASED
    docs.touch(ctx, wo)
    return str(wo.id)


def _action_date(ctx: CommandContext, body: dict[str, Any]) -> date:
    value = body.get("date")
    return dl.today(ctx) if value in (None, "") else routes.parse_date(value)


def complete(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    """`work_order.complete {date?, reason?}`：已下達或生產中 → 已完工；完工數量不足計畫數量時
    必須填原因（422 complete_reason_required）。"""
    dl.only_keys(body, {"date", "reason"})
    wo = docs.load(ctx, WorkOrderRow, doc_id, expect_version=version)
    docs.require_status(wo, RELEASED, IN_PROGRESS, verb="完工")
    reason = master.text_value(
        body.get("reason"), field="reason", max_len=REASON_MAX, code="payload_invalid"
    )
    if Decimal(wo.completed_qty) < Decimal(wo.planned_qty) and reason is None:
        raise Problem(
            422,
            "complete_reason_required",
            "完工數量還沒達到計畫數量，請填寫提前完工的原因，例如訂單取消或材料不足",
        )
    day = _action_date(ctx, body)
    date_guard.check(ctx, day, KIND)
    wo.status = COMPLETED
    wo.completed_on = day
    wo.complete_reason = reason
    docs.touch(ctx, wo)
    return str(wo.id)


def close(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    """`work_order.close {date?}`：已下達、生產中或已完工 → 已結案；下游的草稿一併作廢
    （結案後再也不能過帳）。"""
    dl.only_keys(body, {"date"})
    wo = docs.load(ctx, WorkOrderRow, doc_id, expect_version=version)
    docs.require_status(wo, *OPEN, verb="結案")
    day = _action_date(ctx, body)
    date_guard.check(ctx, day, KIND)
    _void_drafts(ctx, wo, downstream_docs(ctx, wo), "結案")
    wo.status = CLOSED
    wo.closed_on = day
    docs.touch(ctx, wo)
    return str(wo.id)


# --- 下游單據與作廢 ---------------------------------------------------------------------


def downstream_tables() -> list[docs.DocTable]:
    """掛在工單上的單據種類：登記的單據表中有 `work_order_id` 欄位的（領料、退料、完工入庫…），
    由登記推得，不另外維護清單。"""
    return [t for t in docs.doc_tables() if t.kind != KIND and hasattr(t.model, "work_order_id")]


def downstream_docs(ctx: CommandContext, wo: WorkOrderRow) -> list[tuple[docs.DocTable, Any]]:
    """工單的下游單據（不含作廢的），依單據日期與建立時間。"""
    out: list[tuple[docs.DocTable, Any]] = []
    for table in downstream_tables():
        model: Any = table.model
        stmt = (
            select(model)
            .where(model.workspace_id == wo.workspace_id, model.work_order_id == wo.id)
            .where(model.status != table.void_status)
        )
        out.extend((table, row) for row in ctx.db.execute(stmt).scalars())
    out.sort(key=lambda pair: (pair[1].doc_date, pair[1].created_at))
    return out


def _blockers(
    wo: WorkOrderRow, downstream: list[tuple[docs.DocTable, Any]]
) -> list[docs.VoidBlocker]:
    """有已過帳（不是草稿）的下游單據時不能作廢；`downstream` 是 `downstream_docs` 的結果。"""
    posted = any(row.status not in table.draft_statuses for table, row in downstream)
    if wo.status == DRAFT or not posted:
        return []
    return [
        docs.VoidBlocker(
            "這張工單已經有領料或完工入庫，不能作廢",
            alternative_label="結案" if wo.status in OPEN else None,
            alternative_verb="close" if wo.status in OPEN else None,
        )
    ]


def void(ctx: CommandContext, body: dict[str, Any], doc_id: str, version: int) -> str:
    """`work_order.void {reason}`：沒有已過帳的下游單據時才能作廢。"""
    reason = dl.void_reason(body)
    wo = docs.load(ctx, WorkOrderRow, doc_id, expect_version=version)
    docs.require_status(wo, DRAFT, *OPEN, verb="作廢")
    downstream = downstream_docs(ctx, wo)
    docs.ensure_voidable(_blockers(wo, downstream))
    date_guard.check(ctx, wo.doc_date, KIND, only=DATE_CHECKS)
    _void_drafts(ctx, wo, downstream, "作廢")
    docs.mark_voided(ctx, wo, reason)
    return str(wo.id)


def _void_drafts(
    ctx: CommandContext, wo: WorkOrderRow, downstream: list[tuple[docs.DocTable, Any]], verb: str
) -> None:
    """下游的草稿（領料單、退料單、完工入庫單…）一併作廢，不留下再也不能過帳的草稿。"""
    for table, row in downstream:
        if row.status in table.draft_statuses:
            docs.mark_voided(ctx, row, f"工單 {wo.doc_no} {verb}，一併作廢")


# --- 輸出 -------------------------------------------------------------------------------


def outstanding(m: WoMaterialRow) -> Decimal:
    """還沒領足的量：`應領 − (已領 − 已退)`，不小於 0。"""
    left = Decimal(m.required_qty) - (Decimal(m.issued_qty) - Decimal(m.returned_qty))
    return max(left, Decimal(0))


def unsent(m: WoMaterialRow) -> Decimal:
    """委外工單還沒發到協力廠的量：`應領 − 已發`，不小於 0。"""
    return max(Decimal(m.required_qty) - Decimal(m.sent_qty), Decimal(0))


# 領出（領料、倒扣）與退回材料的異動種類
TAKE_MOVE = "issue"
RETURN_MOVE = "material_return"


def taken_lots(ctx: CommandContext, wo: WorkOrderRow) -> dict[uuid.UUID, dict[uuid.UUID, Decimal]]:
    """商品 id → 批號 id → 這張工單已領出（領料單與完工入庫倒扣）減去已退回的淨量，只列大於 0 的。

    依下游單據的庫存異動加總（作廢的反向異動一併加總，淨額就是有效的量）；單據種類由登記推得
    （`downstream_tables`）。委外工單的發料（`subcontract_out`）不算領出。"""
    totals: dict[uuid.UUID, dict[uuid.UUID, Decimal]] = {}
    for table in downstream_tables():
        model: Any = table.model
        stmt = (
            select(MoveRow.item_id, MoveRow.lot_id, func.sum(MoveRow.qty))
            .join(
                model, and_(model.workspace_id == MoveRow.workspace_id, model.id == MoveRow.doc_id)
            )
            .where(MoveRow.workspace_id == wo.workspace_id, MoveRow.doc_kind == table.kind)
            .where(model.work_order_id == wo.id)
            .where(MoveRow.move_kind.in_((TAKE_MOVE, RETURN_MOVE)))  # type: ignore[attr-defined]
            .where(MoveRow.lot_id.is_not(None))  # type: ignore[union-attr]
            .group_by(MoveRow.item_id, MoveRow.lot_id)
        )
        for item_id, lot_id, qty in ctx.db.execute(stmt):
            lots = totals.setdefault(item_id, {})
            lots[lot_id] = lots.get(lot_id, Decimal(0)) - Decimal(qty)
    return {
        item: {lot: q for lot, q in lots.items() if q > 0}
        for item, lots in totals.items()
        if any(q > 0 for q in lots.values())
    }


def _create_actions(
    ctx: CommandContext, wo: WorkOrderRow, rows: list[WoMaterialRow]
) -> list[dict[str, str]]:
    """可以由工單建立的下游單據，依身分過濾（目標單據的 `create` 命令）。"""
    if wo.status not in OPEN:
        return []
    issue = {"kind": "mfg_issue", "label": "發料到協力廠" if wo.subcontract else "領料"}
    receipt = {"kind": "mfg_fg_receipt", "label": "完工入庫"}
    if wo.subcontract:
        short = any(unsent(m) > 0 for m in rows)
    else:
        short = any(not m.backflush and outstanding(m) > 0 for m in rows)
    out = [issue, receipt] if short else [receipt, issue]
    # 委外工單沒有退料（協力廠的剩料以調撥單調回）
    if not wo.subcontract and any(Decimal(m.issued_qty) > Decimal(m.returned_qty) for m in rows):
        out.append({"kind": "mfg_material_return", "label": "退料"})
    return [a for a in out if _may_create(ctx, a["kind"])]


def _may_create(ctx: CommandContext, kind: str) -> bool:
    try:
        table = docs.doc_table(kind)
    except KeyError:
        return False  # 尚未登記的單據種類（例如之後的 Task 才加入）不顯示
    return routes.may_run(ctx, f"{table.action_prefix}.create")


def _secondary(wo: WorkOrderRow) -> list[dict[str, str]]:
    if wo.status in (RELEASED, IN_PROGRESS):
        return [{"verb": "complete", "label": "完工"}, {"verb": "close", "label": "結案"}]
    if wo.status == COMPLETED:
        return [{"verb": "close", "label": "結案"}]
    return []


def _flow(wo: WorkOrderRow, downstream: list[tuple[docs.DocTable, Any]]) -> list[dict[str, Any]]:
    flow: list[dict[str, Any]] = [
        {
            "kind": KIND,
            "id": str(wo.id),
            "doc_no": wo.doc_no,
            "label": "工單",
            "state": "pending" if wo.status == DRAFT else "done",
            "progress": None,
        }
    ]
    for table, row in downstream:
        flow.append(
            {
                "kind": table.kind,
                "id": str(row.id),
                "doc_no": row.doc_no,
                "label": table.label,
                "state": "pending" if row.status in table.draft_statuses else "done",
                "progress": None,
            }
        )
    return flow


def material_out(
    m: WoMaterialRow,
    names: dl.Names,
    lots: dict[uuid.UUID, Decimal] | None = None,
) -> dict[str, Any]:
    """`returnable_lots` 是可以退回的批號 `[{lot_no, qty}]`（`taken_lots`；不是批號商品、委外工單
    或沒有傳 `lots` 時是空清單），依批號排序。"""
    returnable = sorted(
        ({"lot_no": names.lot_no(lot), "qty": dl.fmt(q)} for lot, q in (lots or {}).items()),
        key=lambda r: r["lot_no"] or "",
    )
    return {
        "id": str(m.id),
        "line_no": m.line_no,
        **names.item(m.item_id),
        "line_qty": dl.fmt(Decimal(m.line_qty)),
        "base_qty": dl.fmt(Decimal(m.base_qty)),
        "scrap_pct": dl.fmt(Decimal(m.scrap_pct)),
        "backflush": m.backflush,
        "required_qty": dl.fmt(Decimal(m.required_qty)),
        "issued_qty": dl.fmt(Decimal(m.issued_qty)),
        "returned_qty": dl.fmt(Decimal(m.returned_qty)),
        "sent_qty": dl.fmt(Decimal(m.sent_qty)),
        "notes": m.notes,
        "returnable_lots": returnable,
    }


def out(ctx: CommandContext, wo: WorkOrderRow) -> dict[str, Any]:
    rows = materials_of(ctx, wo)
    # 委外工單不能退料（剩料以調撥單調回），不列可退批號
    taken = {} if wo.subcontract else taken_lots(ctx, wo)
    names = dl.Names(ctx).load(
        {wo.item_id, *(m.item_id for m in rows)},
        {wo.issue_warehouse_id, wo.fg_warehouse_id},
        {lot for lots in taken.values() for lot in lots},
    )
    voidable = wo.status in (DRAFT, *OPEN)
    downstream = downstream_docs(ctx, wo)
    data = docs.header_out(
        wo,
        lines=[],
        flow=_flow(wo, downstream),
        void=docs.void_out(_blockers(wo, downstream) if voidable else [], allowed_status=voidable),
        next_action={"verb": "release", "label": "下達工單"} if wo.status == DRAFT else None,
    )
    item = names.item(wo.item_id)
    bom = (
        ctx.db.get(MfgBomRow, {"workspace_id": wo.workspace_id, "id": wo.bom_id})
        if wo.bom_id
        else None
    )
    supplier_name = (
        pur_lines.party_names(ctx, {wo.supplier_id}).get(wo.supplier_id)
        if wo.supplier_id is not None
        else None
    )
    data.update(
        {
            "item_id": item["item_id"],
            "item_code": item["item_code"],
            "item_name": item["item_name"],
            "unit": item["unit"],
            "bom_id": str(wo.bom_id) if wo.bom_id else None,
            "bom_version": bom.version if bom is not None else None,
            "planned_qty": dl.fmt(Decimal(wo.planned_qty)),
            "completed_qty": dl.fmt(Decimal(wo.completed_qty)),
            "planned_start": wo.planned_start.isoformat() if wo.planned_start else None,
            "planned_end": wo.planned_end.isoformat() if wo.planned_end else None,
            "issue_warehouse_id": str(wo.issue_warehouse_id),
            "issue_warehouse_name": names.warehouse_name(wo.issue_warehouse_id),
            "fg_warehouse_id": str(wo.fg_warehouse_id),
            "fg_warehouse_name": names.warehouse_name(wo.fg_warehouse_id),
            "subcontract": wo.subcontract,
            "supplier_id": str(wo.supplier_id) if wo.supplier_id else None,
            "supplier_name": supplier_name,
            "subcontract_unit_price_minor": wo.subcontract_unit_price_minor,
            "completed_on": wo.completed_on.isoformat() if wo.completed_on else None,
            "closed_on": wo.closed_on.isoformat() if wo.closed_on else None,
            "complete_reason": wo.complete_reason,
            "materials": [material_out(m, names, taken.get(m.item_id)) for m in rows],
            "create_actions": _create_actions(ctx, wo, rows),
            "secondary_actions": _secondary(wo),
        }
    )
    return data


def summary(ctx: CommandContext, wo: WorkOrderRow) -> dict[str, Any]:
    names = dl.Names(ctx).load({wo.item_id})
    item = names.item(wo.item_id)
    label = " ".join(x for x in (item["item_code"], item["item_name"]) if x)
    data = dl.summary(wo, label or None)
    data.update(
        {
            "item_id": item["item_id"],
            "item_code": item["item_code"],
            "item_name": item["item_name"],
            "unit": item["unit"],
            "planned_qty": dl.fmt(Decimal(wo.planned_qty)),
            "completed_qty": dl.fmt(Decimal(wo.completed_qty)),
            "subcontract": wo.subcontract,
        }
    )
    return data
