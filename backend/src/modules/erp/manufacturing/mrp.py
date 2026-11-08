"""物料需求規劃（MRP，子專案 2 §5.9）：依訂單、工單用料與 BOM 多階展開，建議要買什麼、要做什麼。

`compute(db, company_id, today) -> list[PlannedLine]` 只讀取，不寫任何資料：

1. 商品層級 = `graph.levels(使用中 BOM 的主件 → 元件)`；依層級由高到低處理（成品先、原料後）。
2. 每項商品的需求：
   - 已確認、部分出貨訂單未出貨的庫存數量（`sales.api.open_demand`，組合商品展開成單品；
     日期是交期）；
   - 已下達、生產中工單每項用料還沒領足的量 `max(應領 − (已領 − 已退), 0)`；委外工單是還沒發到
     協力廠的量 `max(應領 − 已發, 0)`（發出去的材料已在不計入的協力廠倉）。日期是預計開工日，
     沒有用今天；
   - 上層建議生產量經 `boms.need` 展開的相依需求（日期是上層的建議下單日）。
3. 供給：nettable 倉庫的在庫量（不是可售量，訂單已經算在需求裡）、已確認與部分進貨採購單
   未進貨的量（日期是預計到貨日）、已下達與生產中工單 `max(計畫 − 已完工, 0)`（日期是預計
   完工日）。沒有日期的供給視為今天就有。草稿採購單與草稿工單不計入，只列在該行的 `drafts`。
4. 淨需求 = 需求合計 + 安全存量 − 供給合計；大於 0 才建議。建議量 = `max(淨需求, 最小訂購量)`
   向上取到訂購倍數，不允許小數的商品再無條件進位到整數。
5. 需要日 = 依日期累加需求、扣掉同日以前到貨的供給後，第一次低於安全存量的日期（沒有日期的
   需求視為今天）；建議下單日 = 需要日 − 前置天數；早於今天時 `late`。只因安全存量不足（需求
   合計不超過供給合計）時，需要日 = 今天 + 前置天數，建議下單日就是今天，不算落後。
6. 種類依商品的補貨方式（`buy`、`make`、`subcontract`，沒設定的當作外購）；外購與委外帶商品的
   預設供應商，自製不帶供應商。自製或委外而沒有使用中 BOM 時照樣列出，`reason` 註明
   「沒有使用中的 BOM」，不再往下展開。
7. `reason` 是一句白話：依序列出需求來源與數量，再寫現有、在途（與安全存量），例如
   「訂單 SO-202611-0001 需要 10 件、工單 WO-202611-0002 需要 8 件，現有 2 件，在途 0 件」。
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import select
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import availability, bundles
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.manufacturing import boms, graph, work_orders
from src.modules.erp.manufacturing.wo_entity import WoMaterialRow, WorkOrderRow
from src.modules.erp.purchasing import api as purchasing
from src.modules.erp.purchasing import orders as po
from src.modules.erp.sales import api as sales

BUY = "buy"
MAKE = "make"
SUBCONTRACT = "subcontract"
# 工單在這些狀態才算需求（用料）與供給（產出）
ACTIVE_WO = (work_orders.RELEASED, work_orders.IN_PROGRESS)
NO_BOM = "沒有使用中的 BOM"
_ZERO = Decimal(0)


@dataclass(frozen=True)
class PlannedLine:
    kind: str
    item_id: uuid.UUID
    supplier_id: uuid.UUID | None
    qty: Decimal
    due_date: date
    release_date: date
    late: bool
    reason: str
    drafts: list[dict[str, str]] = field(default_factory=list)


@dataclass
class _Flow:
    """一筆需求或供給：`when` 為 None 時視為今天；`source` 是理由裡的來源（需求才有）。"""

    when: date | None
    qty: Decimal
    source: str | None = None


def _cycle() -> Problem:
    return Problem(422, "bom_cycle", "使用中的 BOM 形成循環，無法計算物料需求。請先修正 BOM")


def _size(net: Decimal, item: ItemRow) -> Decimal:
    qty = max(net, Decimal(item.min_order_qty))
    multiple = Decimal(item.order_multiple)
    if multiple > 0:
        qty = (qty / multiple).to_integral_value(rounding=ROUND_CEILING) * multiple
    if not item.allow_fraction:
        qty = qty.to_integral_value(rounding=ROUND_CEILING)
    return qty


def _need_date(
    today: date, hand: Decimal, safety: Decimal, needs: list[_Flow], supply: list[_Flow]
) -> date:
    def on(flow: _Flow) -> date:
        return flow.when or today

    days = sorted({today} | {on(f) for f in needs})
    for day in days:
        have = hand + sum((f.qty for f in supply if on(f) <= day), _ZERO)
        used = sum((f.qty for f in needs if on(f) <= day), _ZERO)
        if have - used < safety:
            return day
    return days[-1]


def _reason(
    item: ItemRow,
    needs: list[_Flow],
    hand: Decimal,
    incoming: Decimal,
    *,
    no_bom: bool,
) -> str:
    unit = item.stock_unit
    by_source: dict[str, Decimal] = {}
    for flow in needs:
        key = flow.source or ""
        by_source[key] = by_source.get(key, _ZERO) + flow.qty
    # 「訂單 SO-…」與「需要」之間空一格；以中文括號結尾的來源（建議生產「…」）不空
    parts = [
        f"{source}{'' if source.endswith('」') else ' '}需要 {format_qty(q)} {unit}"
        for source, q in by_source.items()
    ]
    text = "、".join(parts)
    stock = f"現有 {format_qty(hand)} {unit}，在途 {format_qty(incoming)} {unit}"
    text = f"{text}，{stock}" if text else stock
    safety = Decimal(item.safety_stock)
    if safety > 0:
        text += f"，安全存量 {format_qty(safety)} {unit}"
    if no_bom:
        text += f"，{NO_BOM}"
    return text


def _items(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, ItemRow]:
    rows = db.execute(
        select(ItemRow)
        .where(ItemRow.workspace_id == company_id, ItemRow.archived_at.is_(None))  # type: ignore[union-attr]
        .where(ItemRow.item_type.in_(bundles.STOCKED_TYPES))  # type: ignore[attr-defined]
        .order_by(ItemRow.seq)  # type: ignore[arg-type]
    ).scalars()
    return {row.id: row for row in rows}


def _work_orders(
    db: Session, company_id: uuid.UUID, statuses: tuple[str, ...]
) -> list[WorkOrderRow]:
    return list(
        db.execute(
            select(WorkOrderRow)
            .where(WorkOrderRow.workspace_id == company_id)
            .where(WorkOrderRow.status.in_(statuses))  # type: ignore[attr-defined]
            .order_by(WorkOrderRow.seq)  # type: ignore[arg-type]
        ).scalars()
    )


def _materials(db: Session, company_id: uuid.UUID, wos: list[WorkOrderRow]) -> list[WoMaterialRow]:
    if not wos:
        return []
    return list(
        db.execute(
            select(WoMaterialRow)
            .where(WoMaterialRow.workspace_id == company_id)
            .where(WoMaterialRow.work_order_id.in_([w.id for w in wos]))  # type: ignore[attr-defined]
            .order_by(WoMaterialRow.line_no)  # type: ignore[arg-type]
        ).scalars()
    )


def _add_draft(
    drafts: dict[uuid.UUID, list[dict[str, str]]], item: uuid.UUID, kind: str, no: str
) -> None:
    rows = drafts.setdefault(item, [])
    entry = {"kind": kind, "doc_no": no}
    if entry not in rows:
        rows.append(entry)


def compute(db: Session, company_id: uuid.UUID, today: date) -> list[PlannedLine]:
    items = _items(db, company_id)
    edges = boms.active_bom_edges(db, company_id)
    try:
        level = graph.levels(edges)
    except ValueError as exc:
        raise _cycle() from exc

    needs: dict[uuid.UUID, list[_Flow]] = {}
    supply: dict[uuid.UUID, list[_Flow]] = {}
    drafts: dict[uuid.UUID, list[dict[str, str]]] = {}

    for d in sales.open_demand(db, company_id):
        needs.setdefault(d.item_id, []).append(_Flow(d.due_date, d.qty, f"訂單 {d.doc_no}"))
    active = _work_orders(db, company_id, ACTIVE_WO)
    by_id = {w.id: w for w in active}
    for m in _materials(db, company_id, active):
        wo = by_id[m.work_order_id]
        # 委外工單發出去的材料已離開可用倉（協力廠倉不計入），剩餘需求是還沒發的量
        left = work_orders.unsent(m) if wo.subcontract else work_orders.outstanding(m)
        if left > 0:
            needs.setdefault(m.item_id, []).append(
                _Flow(wo.planned_start, left, f"工單 {wo.doc_no}")
            )
    for wo in active:
        left = Decimal(wo.planned_qty) - Decimal(wo.completed_qty)
        if left > 0:
            supply.setdefault(wo.item_id, []).append(_Flow(wo.planned_end, left))
    for s in purchasing.open_order_supply(db, company_id):
        supply.setdefault(s.item_id, []).append(_Flow(s.due_date, s.qty))
    for s in purchasing.draft_order_supply(db, company_id):
        _add_draft(drafts, s.item_id, po.KIND, s.doc_no)
    for wo in _work_orders(db, company_id, (work_orders.DRAFT,)):
        _add_draft(drafts, wo.item_id, work_orders.KIND, wo.doc_no)

    hand_of = availability.on_hand(db, company_id, list(items))
    order = sorted(items.values(), key=lambda i: (-level.get(i.id, 0), i.seq or 0))
    out: list[PlannedLine] = []
    for item in order:
        item_needs = needs.get(item.id, [])
        item_supply = supply.get(item.id, [])
        hand = hand_of.get(item.id, _ZERO)
        incoming = sum((f.qty for f in item_supply), _ZERO)
        safety = Decimal(item.safety_stock)
        net = sum((f.qty for f in item_needs), _ZERO) + safety - hand - incoming
        if net <= 0:
            continue
        qty = _size(net, item)
        lead = timedelta(days=item.lead_time_days or 0)
        if net - safety <= 0:
            # 只因安全存量不足：需求都有供給，最快今天下單、前置天數後到貨，不算落後
            due = today + lead
        else:
            due = _need_date(today, hand, safety, item_needs, item_supply)
        release = due - lead
        kind = item.replenish or BUY
        bom = boms.active_bom(db, company_id, item.id) if kind in (MAKE, SUBCONTRACT) else None
        no_bom = kind in (MAKE, SUBCONTRACT) and bom is None
        out.append(
            PlannedLine(
                kind=kind,
                item_id=item.id,
                supplier_id=item.default_supplier_id if kind != MAKE else None,
                qty=qty,
                due_date=due,
                release_date=release,
                late=release < today,
                reason=_reason(item, item_needs, hand, incoming, no_bom=no_bom),
                drafts=drafts.get(item.id, []),
            )
        )
        if bom is None:
            continue
        for line in boms.bom_lines(db, company_id, bom.id):
            child = items.get(line.component_item_id)
            if child is None:
                continue
            q = boms.need(
                qty,
                Decimal(line.qty),
                Decimal(bom.base_qty),
                Decimal(line.scrap_pct),
                child.allow_fraction,
            )
            if q > 0:
                needs.setdefault(child.id, []).append(_Flow(release, q, f"建議生產「{item.name}」"))
    return out
