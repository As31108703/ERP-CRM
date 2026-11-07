"""工單成本（子專案 2 §5.6 第 3 步、§5.10）：成本結算的試算預覽與確認共用，這裡只讀不寫。

每張工單分四欄（`material`、`labor`、`overhead`、`subcontract`，金額都是分）：
`可用 = 期初（上個已結算月份 cst_wo_cost 的期末）+ 本月投入`，`期末 = 可用 − 轉出 − 損失`。

- **本月投入**：材料 = 本月屬於這張工單的 `issue`（領料單、完工入庫的倒扣）− `material_return`
  的成本（由 `compute` 依材料的當月平均成本逐筆計價後交給 `settle`）；委外 = 本月委外完工入庫的
  加工費（`subcontract.fees_by_receipt`）；人工、製造費用 = `allocate` 的分攤額。
- **工費分攤**（`allocate`）：本月所有完工入庫的工時合計大於 0 時依每張完工入庫單的
  `工時 × 100` 分到入庫單（`hours`）；否則依各工單本月材料成本分到工單，工單內再依完工數量分到
  入庫單（`material`，說明「本月沒有工時資料，改用材料成本比例分攤」）。分攤對象是本月有已過帳
  完工入庫或領料單的工單；有工費卻沒有對象（或權重合計為 0）時 `blocked`（`basis` 為 None），
  結算 409。
  一律用 `pricing.allocate`（捨去後尾差放在權重最大的一列）。
- **轉出與損失**（`settle`）：工單在本月底以前完工或結案時，本月有完工入庫就把四欄「可用」全部
  依完工數量分到各入庫單（「可用」為負的欄轉出 0），沒有就全部轉為生產損失；部分完工時每張
  入庫單的材料轉出 =
  `round_half_up(Σ need(入庫數量, 用量, 基準量, 損耗率, True) × 材料當月平均成本)`，
  人工、製造費用為分到該入庫單的金額，委外為該入庫單的加工費；任一欄的轉出合計超過「可用」時改以完工數量重新
  分配「可用」（「可用」為負的欄轉出 0，不進完工入庫成本）。期末每欄不小於 0：「可用」為負的欄
  （例如退料以較高的當月平均成本入帳）以負數計入生產損失（沖減），讓
  `期初 + 投入 − 轉出 − 損失 = 期末` 恆成立。
- 作廢的完工入庫單（同月內原異動與反向異動）不列入：只看已過帳的入庫單。

工單與單據的關係由單據登記推得（登記的單據表中有 `work_order_id` 欄位的），不另外維護清單。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core.twd import decimal_context, round_half_up
from src.modules.erp.common import docs, pricing
from src.modules.erp.manufacturing import boms, graph, subcontract
from src.modules.erp.manufacturing.wo_entity import FgReceiptRow, IssueRow, WorkOrderRow

WO_TABLE = WorkOrderRow.__tablename__
PARTS = ("material", "labor", "overhead", "subcontract")
HOURS = "hours"
MATERIAL = "material"
MATERIAL_NOTICE = "本月沒有工時資料，改用材料成本比例分攤"
NO_TARGET = "本月有人工或製造費用，但沒有工單有完工入庫或領料可以分攤"
# 權重的整數化：工時到 0.01 小時、數量到 0.0001（`NUMERIC(10,2)`、`NUMERIC(18,4)`）
HOURS_SCALE = 100
QTY_SCALE = 10000
# 會計入工單材料成本的異動種類
MATERIAL_KINDS = ("issue", "material_return")
_ZERO = Decimal(0)

Cols = dict[str, int]


def zero() -> Cols:
    return {p: 0 for p in PARTS}


def total(cols: Cols) -> int:
    return sum(cols.values())


def yuan(minor: int) -> str:
    """分 → 元的文字（`300` → `3`、`12345` → `123.45`、`1234500` → `12,345`）。"""
    sign = "-" if minor < 0 else ""
    whole, cents = divmod(abs(minor), 100)
    return f"{sign}{whole:,}" + (f".{cents:02d}" if cents else "")


# --- 工單與單據 ---------------------------------------------------------------------------


def doc_union() -> str:
    """掛在工單上的單據 `(doc_kind, workspace_id, id, work_order_id, status)` 的子查詢，
    由單據登記推得（有 `work_order_id` 欄位的單據表）。"""
    parts = [
        f"SELECT '{t.kind}' AS doc_kind, workspace_id, id, work_order_id, status FROM {t.kind}"
        for t in docs.doc_tables()
        if t.kind != WO_TABLE and hasattr(t.model, "work_order_id")
    ]
    if not parts:
        return (
            "(SELECT CAST(NULL AS text) AS doc_kind, CAST(NULL AS uuid) AS workspace_id, "
            "CAST(NULL AS uuid) AS id, CAST(NULL AS uuid) AS work_order_id, "
            "CAST(NULL AS text) AS status WHERE false)"
        )
    return "(" + " UNION ALL ".join(parts) + ")"


def move_work_order_join(alias: str = "d") -> str:
    """`inv_move m` 的領料、退料異動接到工單（其他異動的 `{alias}.work_order_id` 為 null）。"""
    kinds = ", ".join(f"'{k}'" for k in MATERIAL_KINDS)
    return (
        f"LEFT JOIN {doc_union()} {alias} ON m.move_kind IN ({kinds}) "
        f"AND {alias}.workspace_id = m.workspace_id AND {alias}.doc_kind = m.doc_kind "
        f"AND {alias}.id = m.doc_id"
    )


@dataclass
class Receipt:
    id: uuid.UUID
    work_order_id: uuid.UUID
    doc_no: str
    doc_date: date
    qty: Decimal
    hours: Decimal | None
    fee: int = 0


@dataclass
class WoInput:
    """一張工單在這個月的固定資料（不隨分攤或平均成本改變）。"""

    id: uuid.UUID
    doc_no: str
    item_id: uuid.UUID
    item_name: str
    item_type: str
    completed_on: date | None
    closed_on: date | None
    # (材料, 用量, 基準量, 損耗率)
    materials: list[tuple[uuid.UUID, Decimal, Decimal, Decimal]]
    open: Cols
    receipts: list[Receipt]
    # 本月有已過帳的領料單（含發料到協力廠）
    issued: bool
    # 本月有領料、退料或完工入庫的庫存異動
    moved: bool

    @property
    def target(self) -> bool:
        """工費的分攤對象：本月有完工入庫或領料。"""
        return bool(self.receipts) or self.issued

    def done(self, month_end: date) -> bool:
        """本月底以前（含本月）已完工或結案。"""
        return any(d is not None and d < month_end for d in (self.completed_on, self.closed_on))

    @property
    def fg_qty(self) -> Decimal:
        return sum((r.qty for r in self.receipts), _ZERO)

    @property
    def hours(self) -> Decimal:
        return sum((r.hours or _ZERO for r in self.receipts), _ZERO)


@dataclass
class Inputs:
    yyyymm: str
    orders: dict[uuid.UUID, WoInput]

    @property
    def receipts(self) -> list[Receipt]:
        """本月已過帳的完工入庫單，依單據日期、單號。"""
        out = [r for wo in self.orders.values() for r in wo.receipts]
        return sorted(out, key=lambda r: (r.doc_date, r.doc_no, str(r.id)))

    def sorted_orders(self) -> list[WoInput]:
        return sorted(self.orders.values(), key=lambda w: (w.doc_no, str(w.id)))


def _ids(rows: Any) -> set[uuid.UUID]:
    return {r[0] for r in rows}


def _moved(db: Session, company_id: uuid.UUID, yyyymm: str) -> set[uuid.UUID]:
    start, end = docs.month_range(yyyymm)
    return _ids(
        db.execute(
            text(
                f"SELECT DISTINCT d.work_order_id FROM inv_move m JOIN {doc_union()} d "
                "ON d.workspace_id = m.workspace_id AND d.doc_kind = m.doc_kind "
                "AND d.id = m.doc_id WHERE m.workspace_id = :c "
                "AND m.doc_date >= :s AND m.doc_date < :e"
            ),
            {"c": company_id, "s": start, "e": end},
        ).all()
    )


def openings(db: Session, company_id: uuid.UUID, yyyymm: str) -> dict[uuid.UUID, Cols]:
    """每張工單最近一個已結算月份（早於 `yyyymm`）的期末，只列不為 0 的。"""
    rows = db.execute(
        text(
            "SELECT DISTINCT ON (work_order_id) work_order_id, end_material, end_labor, "
            "end_overhead, end_subcontract FROM cst_wo_cost "
            "WHERE workspace_id = :c AND yyyymm < :m ORDER BY work_order_id, yyyymm DESC"
        ),
        {"c": company_id, "m": yyyymm},
    ).all()
    out: dict[uuid.UUID, Cols] = {}
    for wo, *values in rows:
        cols = dict(zip(PARTS, (int(v) for v in values), strict=True))
        if any(cols.values()):
            out[wo] = cols
    return out


def _receipts(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[Receipt]:
    start, end = docs.month_range(yyyymm)
    rows = db.execute(
        text(
            "SELECT id, work_order_id, doc_no, doc_date, qty, labor_hours "
            f"FROM {FgReceiptRow.__tablename__} WHERE workspace_id = :c AND status = :p "
            "AND doc_date >= :s AND doc_date < :e ORDER BY doc_date, doc_no, id"
        ),
        {"c": company_id, "p": docs.POSTED, "s": start, "e": end},
    ).all()
    fees = subcontract.fees_by_receipt(db, company_id, yyyymm)
    return [
        Receipt(
            id=r[0],
            work_order_id=r[1],
            doc_no=r[2],
            doc_date=r[3],
            qty=Decimal(r[4]),
            hours=Decimal(r[5]) if r[5] is not None else None,
            fee=fees.get(r[0], 0),
        )
        for r in rows
    ]


def _issued(db: Session, company_id: uuid.UUID, yyyymm: str) -> set[uuid.UUID]:
    start, end = docs.month_range(yyyymm)
    return _ids(
        db.execute(
            text(
                f"SELECT DISTINCT work_order_id FROM {IssueRow.__tablename__} "
                "WHERE workspace_id = :c AND status = :p AND doc_date >= :s AND doc_date < :e"
            ),
            {"c": company_id, "p": docs.POSTED, "s": start, "e": end},
        ).all()
    )


def _materials(
    db: Session, company_id: uuid.UUID, ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[tuple[uuid.UUID, Decimal, Decimal, Decimal]]]:
    out: dict[uuid.UUID, list[tuple[uuid.UUID, Decimal, Decimal, Decimal]]] = {}
    if not ids:
        return out
    rows = db.execute(
        text(
            "SELECT work_order_id, item_id, line_qty, base_qty, scrap_pct FROM mfg_wo_material "
            "WHERE workspace_id = :c AND work_order_id = ANY(:ids) ORDER BY work_order_id, line_no"
        ),
        {"c": company_id, "ids": ids},
    ).all()
    for wo, item, line_qty, base_qty, scrap in rows:
        out.setdefault(wo, []).append((item, Decimal(line_qty), Decimal(base_qty), Decimal(scrap)))
    return out


def load(db: Session, company_id: uuid.UUID, yyyymm: str) -> Inputs:
    """這個月有成本的工單：有領料、退料、完工入庫或發料，或上月結轉在製品的。"""
    moved = _moved(db, company_id, yyyymm)
    opening = openings(db, company_id, yyyymm)
    receipts = _receipts(db, company_id, yyyymm)
    issued = _issued(db, company_id, yyyymm)
    ids = sorted(moved | set(opening) | {r.work_order_id for r in receipts} | issued)
    if not ids:
        return Inputs(yyyymm, {})
    rows = db.execute(
        text(
            f"SELECT w.id, w.doc_no, w.item_id, i.name, i.item_type, w.completed_on, w.closed_on "
            f"FROM {WO_TABLE} w JOIN inv_item i ON i.workspace_id = w.workspace_id "
            "AND i.id = w.item_id WHERE w.workspace_id = :c AND w.id = ANY(:ids)"
        ),
        {"c": company_id, "ids": ids},
    ).all()
    materials = _materials(db, company_id, ids)
    orders: dict[uuid.UUID, WoInput] = {}
    for wo_id, doc_no, item_id, name, item_type, completed_on, closed_on in rows:
        orders[wo_id] = WoInput(
            id=wo_id,
            doc_no=doc_no,
            item_id=item_id,
            item_name=name,
            item_type=item_type,
            completed_on=completed_on,
            closed_on=closed_on,
            materials=materials.get(wo_id, []),
            open=opening.get(wo_id, zero()),
            receipts=[r for r in receipts if r.work_order_id == wo_id],
            issued=wo_id in issued,
            moved=wo_id in moved,
        )
    return Inputs(yyyymm, orders)


# --- 低階碼 -------------------------------------------------------------------------------


def edges(db: Session, company_id: uuid.UUID, inputs: Inputs) -> dict[uuid.UUID, list[uuid.UUID]]:
    """使用中 BOM 的「主件 → 元件」與本月有異動的工單的「主件 → 用料」合併。"""
    out: dict[uuid.UUID, list[uuid.UUID]] = {}
    rows = db.execute(
        text(
            "SELECT b.item_id, l.component_item_id FROM mfg_bom b JOIN mfg_bom_line l "
            "ON l.workspace_id = b.workspace_id AND l.bom_id = b.id "
            "WHERE b.workspace_id = :c AND b.status = 'active' ORDER BY b.seq, l.line_no"
        ),
        {"c": company_id},
    ).all()
    for parent, child in rows:
        out.setdefault(parent, []).append(child)
    for wo in inputs.sorted_orders():
        if not wo.moved:
            continue
        kids = out.setdefault(wo.item_id, [])
        kids.extend(m[0] for m in wo.materials if m[0] not in kids)
    return out


def cycle_reason(db: Session, company_id: uuid.UUID, inputs: Inputs) -> str | None:
    """「工單用料形成循環：A → B → A」；沒有循環時 None。"""
    path = graph.find_cycle(edges(db, company_id, inputs))
    if path is None:
        return None
    rows = db.execute(
        text("SELECT id, name FROM inv_item WHERE workspace_id = :c AND id = ANY(:ids)"),
        {"c": company_id, "ids": list(set(path))},
    ).all()
    names = dict(rows)
    return "工單用料形成循環：" + " → ".join(names.get(i, str(i)) for i in path)


# --- 工費分攤 -------------------------------------------------------------------------------


@dataclass
class Allocation:
    basis: str | None = None
    notice: str | None = None
    # 有工費卻沒有分攤對象：結算 409，預覽以 `notice` 說明
    blocked: bool = False
    labor: dict[uuid.UUID, int] = field(default_factory=dict)
    overhead: dict[uuid.UUID, int] = field(default_factory=dict)
    receipt_labor: dict[uuid.UUID, int] = field(default_factory=dict)
    receipt_overhead: dict[uuid.UUID, int] = field(default_factory=dict)


def basis_of(inputs: Inputs, labor_minor: int, overhead_minor: int) -> str | None:
    """分攤基礎：沒有工費時 None；本月完工入庫有工時為 `hours`，否則 `material`。"""
    if labor_minor == 0 and overhead_minor == 0:
        return None
    hours = sum((r.hours or _ZERO for r in inputs.receipts), _ZERO)
    return HOURS if hours > 0 else MATERIAL


def _qty_weights(receipts: list[Receipt]) -> list[int]:
    return [int(r.qty * QTY_SCALE) for r in receipts]


def allocate(
    inputs: Inputs,
    labor_minor: int,
    overhead_minor: int,
    material_weights: dict[uuid.UUID, int] | None = None,
) -> Allocation:
    """人工、製造費用各自以 `pricing.allocate` 分攤；`material_weights` 是 `material` 基礎時各工單
    本月的材料成本（分）。"""
    basis = basis_of(inputs, labor_minor, overhead_minor)
    if basis is None:
        return Allocation()
    out = Allocation(basis=basis)
    if basis == HOURS:
        receipts = inputs.receipts
        weights = [int((r.hours or _ZERO) * HOURS_SCALE) for r in receipts]
        for amount, per_receipt, per_wo in (
            (labor_minor, out.receipt_labor, out.labor),
            (overhead_minor, out.receipt_overhead, out.overhead),
        ):
            for r, v in zip(receipts, pricing.allocate(amount, weights), strict=True):
                per_receipt[r.id] = v
                per_wo[r.work_order_id] = per_wo.get(r.work_order_id, 0) + v
        return out
    out.notice = MATERIAL_NOTICE
    targets = [wo for wo in inputs.sorted_orders() if wo.target]
    weights = [max((material_weights or {}).get(wo.id, 0), 0) for wo in targets]
    if not targets or sum(weights) == 0:
        return Allocation(basis=None, notice=NO_TARGET, blocked=True)
    for amount, per_receipt, per_wo in (
        (labor_minor, out.receipt_labor, out.labor),
        (overhead_minor, out.receipt_overhead, out.overhead),
    ):
        for wo, v in zip(targets, pricing.allocate(amount, weights), strict=True):
            per_wo[wo.id] = v
            if wo.receipts:
                split = pricing.allocate(v, _qty_weights(wo.receipts))
                for r, part in zip(wo.receipts, split, strict=True):
                    per_receipt[r.id] = part
    return out


# --- 轉出與損失 -------------------------------------------------------------------------------


@dataclass
class WoResult:
    input: WoInput
    in_: Cols
    out: Cols
    loss: int
    end: Cols
    # 完工入庫單 → 四欄轉出；四欄合計是那張入庫單的入庫成本
    receipt_out: dict[uuid.UUID, Cols]
    # 材料 → 本月投入（領料 − 退料，分）
    material_by_item: dict[uuid.UUID, int]
    notice: str | None = None

    def has_cost(self) -> bool:
        return (
            any(self.input.open.values())
            or any(self.in_.values())
            or any(self.out.values())
            or self.loss != 0
            or any(self.end.values())
            or self.input.fg_qty != 0
        )


def standard_material(wo: WoInput, qty: Decimal, avg_of: Callable[[uuid.UUID], Decimal]) -> int:
    """部分完工的材料轉出：`round_half_up(Σ need(qty, …, True) × 材料當月平均成本)`。"""
    with decimal_context():
        value = sum(
            (
                boms.need(qty, line_qty, base_qty, scrap, True) * avg_of(item)
                for item, line_qty, base_qty, scrap in wo.materials
            ),
            _ZERO,
        )
    return round_half_up(value)


def loss_notice(doc_no: str, loss: int) -> str | None:
    """本月沒有完工入庫、剩餘在製成本轉為生產損失時的說明；為負時是沖減生產損失。"""
    if loss > 0:
        return f"工單 {doc_no} 本月沒有完工入庫，剩餘在製成本 {yuan(loss)} 元轉為生產損失"
    if loss < 0:
        return (
            f"工單 {doc_no} 本月沒有完工入庫，剩餘在製成本為負 {yuan(-loss)} 元"
            "（退料估價高於領料），轉入生產損失沖減"
        )
    return None


def settle(
    wo: WoInput,
    material_by_item: dict[uuid.UUID, int],
    alloc: Allocation,
    avg_of: Callable[[uuid.UUID], Decimal],
    month_end: date,
) -> WoResult:
    """一張工單本月的投入、轉出、損失與期末；`month_end` 是下個月 1 號。"""
    in_ = {
        "material": sum(material_by_item.values()),
        "labor": alloc.labor.get(wo.id, 0),
        "overhead": alloc.overhead.get(wo.id, 0),
        "subcontract": sum(r.fee for r in wo.receipts),
    }
    avail = {p: wo.open[p] + in_[p] for p in PARTS}
    receipts = wo.receipts
    weights = _qty_weights(receipts)
    receipt_out = {r.id: zero() for r in receipts}
    loss = 0
    notice = None
    if wo.done(month_end):
        if receipts:
            # 「可用」為負的欄轉出 0（不進完工入庫成本），下面期末小於 0 時轉入生產損失
            for p in PARTS:
                cap = max(avail[p], 0)
                for r, v in zip(receipts, pricing.allocate(cap, weights), strict=True):
                    receipt_out[r.id][p] = v
        else:
            loss = total(avail)
            avail = zero()
            notice = loss_notice(wo.doc_no, loss)
    elif receipts:
        for r in receipts:
            receipt_out[r.id] = {
                "material": standard_material(wo, r.qty, avg_of),
                "labor": alloc.receipt_labor.get(r.id, 0),
                "overhead": alloc.receipt_overhead.get(r.id, 0),
                "subcontract": r.fee,
            }
        for p in PARTS:
            # 「可用」為負的欄不轉進完工入庫成本（轉出為 0），下面期末小於 0 時轉入生產損失
            cap = max(avail[p], 0)
            if sum(receipt_out[r.id][p] for r in receipts) > cap:
                for r, v in zip(receipts, pricing.allocate(cap, weights), strict=True):
                    receipt_out[r.id][p] = v
    out = {p: sum(receipt_out[r.id][p] for r in receipts) for p in PARTS}
    end = {p: avail[p] - out[p] for p in PARTS}
    for p in PARTS:
        if end[p] < 0:
            loss += end[p]
            end[p] = 0
    return WoResult(
        input=wo,
        in_=in_,
        out=out,
        loss=loss,
        end=end,
        receipt_out=receipt_out,
        material_by_item=dict(material_by_item),
        notice=notice,
    )


# --- 整月結果 -------------------------------------------------------------------------------


@dataclass
class Production:
    labor_minor: int
    overhead_minor: int
    allocation: Allocation
    # 有成本的工單，依單號
    orders: list[WoResult]

    def receipt_costs(self) -> dict[uuid.UUID, int]:
        """已過帳完工入庫單 → 入庫成本（四欄轉出合計，分）。"""
        return {rid: total(cols) for wo in self.orders for rid, cols in wo.receipt_out.items()}

    def order(self, wo_id: uuid.UUID) -> WoResult | None:
        return next((o for o in self.orders if o.input.id == wo_id), None)


def month_end(yyyymm: str) -> date:
    _, end = docs.month_range(yyyymm)
    return end


def wip_open(db: Session, company_id: uuid.UUID, yyyymm: str) -> list[dict[str, Any]]:
    """結算檢查的「未完工但已領料的工單」：月底還沒完工或結案、月底以前領料（含倒扣）扣掉退料的
    淨額不為 0 的工單 `[{work_order_id, doc_no, item_name}]`，依單號。"""
    end = month_end(yyyymm)
    rows = db.execute(
        text(
            f"SELECT w.id, w.doc_no, i.name FROM {WO_TABLE} w "
            "JOIN inv_item i ON i.workspace_id = w.workspace_id AND i.id = w.item_id "
            "WHERE w.workspace_id = :c AND w.status NOT IN (:draft, :voided) "
            "AND (w.completed_on IS NULL OR w.completed_on >= :e) "
            "AND (w.closed_on IS NULL OR w.closed_on >= :e) "
            "AND w.id IN (SELECT d.work_order_id FROM inv_move m "
            f"JOIN {doc_union()} d ON d.workspace_id = m.workspace_id "
            "AND d.doc_kind = m.doc_kind AND d.id = m.doc_id "
            "WHERE m.workspace_id = :c AND m.move_kind IN ('issue', 'material_return') "
            "AND m.doc_date < :e "
            "GROUP BY d.work_order_id HAVING sum(m.qty) <> 0) "
            "ORDER BY w.doc_no"
        ),
        {"c": company_id, "e": end, "draft": docs.DRAFT, "voided": docs.VOIDED},
    ).all()
    return [{"work_order_id": str(r[0]), "doc_no": r[1], "item_name": r[2]} for r in rows]
