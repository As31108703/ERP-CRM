"""月加權平均成本的計算（子專案 2 §5.6）：試算預覽與確認結算共用，這裡只讀不寫。

全公司合併、不分倉庫。依異動種類分類：

- 有估價的取得（`VALUED`）：`receipt`、`purchase_return`、`opening` 的 `inflow_value_minor`；
  完工入庫（`PRODUCED`，`fg_receipt`）也是有估價的取得，金額是工單計算的入庫成本
  （`wo_cost`；作廢的完工入庫單原異動與反向異動都是 0）；
- 以平均成本入帳的入庫（`AVG_IN`）：`count_gain`、`adjust_in`、`sales_return`、`store_return`、
  `material_return`（退料）；
- 出庫（`OUT`）：`shipment`、`store_sale`、`count_loss`、`adjust_out`、`issue`（領料、倒扣）；
- `transfer_in`／`transfer_out` 與 `subcontract_out`／`subcontract_in`（發料到協力廠）在全公司
  合併時相互抵銷，不參與。

`avg = (期初金額 + 有估價取得金額) ÷ (期初數量 + 有估價取得數量)`（`Decimal`，取到小數 10 位，
與 `cst_item_cost.avg_unit_cost` 相同）；分母不大於 0 時用最近一個已結算月份的平均成本，沒有就用 0，
有需要計價的異動時在預覽列出「沒有成本資料」。以平均成本計價的每筆異動
`cost_minor = round_half_up(|qty| × avg)`（正數，方向看 `qty`），以 SQL 一次彙總（`round(numeric)`
遠離零進位，與 `round_half_up` 相同）；期末數量 0 而金額不為 0 時，尾差加到當月最後一筆出庫
（依 `doc_date`、`id`）。期末存貨依倉庫類型 `round_half_up(該類期末數量 × avg)`，尾差放在數量最大的
倉庫類型。作廢的單據原異動與反向異動各自計價，淨額為 0。

**低階碼**：`levels(使用中 BOM 的邊 ∪ 本月有異動的工單的「主件 → 用料」)`，依層級由低到高，
每一層先算主件在這一層的工單（用料都在較低層，平均成本已知），把完工入庫成本加到主件的取得，
再算這一層商品的平均成本與每筆異動的成本（領料、退料依工單彙總，交給上一層的工單）。沒有 BOM 與
工單時所有商品同一層，與第一段相同。工費以材料成本比例分攤時，權重是先以「不分攤工費」算一次
得到的各工單材料成本（多階時半成品的平均成本不含本月工費，避免權重與分攤互相依賴）。

全部是集合式 SQL（依商品、異動種類、工單分組）加上逐層、逐工單的 Python 計算，沒有逐筆迴圈。
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core.problem import Problem
from src.core.twd import decimal_context, round_half_up
from src.modules.erp.common import docs, notices
from src.modules.erp.common.qty import format_qty
from src.modules.erp.costing import wo_cost
from src.modules.erp.inventory.bundles import STOCKED_TYPES
from src.modules.erp.inventory.warehouses import KINDS as WAREHOUSE_KINDS
from src.modules.erp.manufacturing import graph

VALUED = ("receipt", "purchase_return", "opening")
FG_RECEIPT = "fg_receipt"
PRODUCED = (FG_RECEIPT,)
AVG_IN = ("count_gain", "adjust_in", "sales_return", "store_return", "material_return")
OUT = ("shipment", "store_sale", "count_loss", "adjust_out", "issue")
AVG_COSTED = AVG_IN + OUT
# 結算時寫 `cost_minor` 的異動種類（存貨金額增減 = sign(qty) × cost_minor）
COST_WRITTEN = AVG_COSTED + PRODUCED
AVG_PLACES = Decimal(1).scaleb(-10)
# 事件 payload 的商品種類鍵（有庫存的商品種類）
ITEM_TYPES = tuple(sorted(STOCKED_TYPES))
ADJUST_REASONS = ("count_gain", "count_loss", "scrap", "sample", "other")
_ZERO = Decimal(0)


# --- 月份 -------------------------------------------------------------------------------


def month_invalid() -> Problem:
    return Problem(422, "month_invalid", "月份格式不正確，請用 YYYYMM，例如 202611")


def parse_month(value: object) -> str:
    """`YYYYMM`；不合法時 422 `month_invalid`。"""
    if not isinstance(value, str):
        raise month_invalid()
    try:
        docs.month_range(value)
    except ValueError:
        raise month_invalid() from None
    return value


def month_of(d: date) -> str:
    return f"{d.year:04d}{d.month:02d}"


def prev_month(yyyymm: str) -> str:
    start, _ = docs.month_range(yyyymm)
    return month_of(start - timedelta(days=1))


def next_month(yyyymm: str) -> str:
    _, end = docs.month_range(yyyymm)
    return month_of(end)


def last_day(yyyymm: str) -> date:
    _, end = docs.month_range(yyyymm)
    return end - timedelta(days=1)


def month_number(yyyymm: str) -> int:
    return int(yyyymm[4:])


def fmt_avg(value: Decimal) -> str:
    """平均成本（分）的文字：不用科學記號、去掉多餘的 0（`1100`、`1085.7142857143`）。"""
    return format(value.normalize(), "f")


# --- 計算結果 ---------------------------------------------------------------------------


@dataclass
class ItemCost:
    item_id: uuid.UUID
    code: str
    name: str
    item_type: str
    open_qty: Decimal = _ZERO
    open_value: int = 0
    in_valued_qty: Decimal = _ZERO
    in_valued_value: int = 0
    in_avg_qty: Decimal = _ZERO
    in_avg_value: int = 0
    avg: Decimal = _ZERO
    out_qty: Decimal = _ZERO
    out_value: int = 0
    end_qty: Decimal = _ZERO
    end_value: int = 0
    # 提醒代碼（`notices.NO_COST_DATA`、`notices.NEGATIVE_AVG_COST`），說明見 `notices.LABELS`
    warning: str | None = None
    # 依異動種類的數量（帶正負號）
    qty_by_kind: dict[str, Decimal] = field(default_factory=dict)
    # 依（異動種類, 調整原因）的存貨金額增減（帶正負號；有估價的取得是 inflow_value_minor）
    value_by_kind: dict[tuple[str, str | None], int] = field(default_factory=dict)
    # 期末存貨依倉庫類型（分），總和等於 end_value
    ending_by_kind: dict[str, int] = field(default_factory=dict)
    # 期末尾差：(異動 id, 加到 cost_minor 的金額)
    residual: tuple[int, int] | None = None

    def sources(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for kind, qty in sorted(self.qty_by_kind.items()):
            value = sum(v for (k, _r), v in self.value_by_kind.items() if k == kind)
            out[kind] = {"qty": format_qty(qty), "value": value}
        return out


@dataclass
class MonthCost:
    yyyymm: str
    items: dict[uuid.UUID, ItemCost]
    # 工單成本與工費分攤（沒有工單時 orders 為空）
    production: wo_cost.Production = field(
        default_factory=lambda: wo_cost.Production(0, 0, wo_cost.Allocation(), [])
    )

    def avg_map(self) -> dict[uuid.UUID, Decimal]:
        return {i: c.avg for i, c in self.items.items()}


# --- SQL ---------------------------------------------------------------------------------


def _item_filter(item_ids: list[uuid.UUID] | None, column: str) -> str:
    return f" AND {column} = ANY(:items)" if item_ids is not None else ""


def _prior(
    db: Session, company_id: uuid.UUID, yyyymm: str, item_ids: list[uuid.UUID] | None
) -> dict[uuid.UUID, tuple[Decimal, int, Decimal]]:
    """每項商品最近一個已結算月份（早於 `yyyymm`）的 (期末數量, 期末金額, 平均成本)。"""
    rows = db.execute(
        text(
            "SELECT DISTINCT ON (item_id) item_id, end_qty, end_value, avg_unit_cost "
            "FROM cst_item_cost WHERE workspace_id = :c AND yyyymm < :m"
            + _item_filter(item_ids, "item_id")
            + " ORDER BY item_id, yyyymm DESC"
        ),
        {"c": company_id, "m": yyyymm, "items": item_ids},
    ).all()
    return {r[0]: (Decimal(r[1]), int(r[2]), Decimal(r[3])) for r in rows}


def _month_rows(
    db: Session, company_id: uuid.UUID, yyyymm: str, item_ids: list[uuid.UUID] | None
) -> list[Any]:
    start, end = docs.month_range(yyyymm)
    return list(
        db.execute(
            text(
                "SELECT item_id, move_kind, reason, sum(qty), sum(inflow_value_minor) "
                "FROM inv_move WHERE workspace_id = :c AND doc_date >= :s AND doc_date < :e"
                + _item_filter(item_ids, "item_id")
                + " GROUP BY item_id, move_kind, reason"
            ),
            {"c": company_id, "s": start, "e": end, "items": item_ids},
        ).all()
    )


AVG_TABLE = "unnest(CAST(:a_items AS uuid[]), CAST(:a_avgs AS numeric[])) AS a(item_id, avg)"
# 每筆異動的成本（分，正數）；結算的 UPDATE 與預覽用同一個運算式
COST_EXPR = "round(abs(m.qty) * a.avg)"


def avg_params(avgs: dict[uuid.UUID, Decimal]) -> dict[str, Any]:
    ids = list(avgs)
    return {"a_items": ids, "a_avgs": [avgs[i] for i in ids]}


def _costed(
    db: Session, company_id: uuid.UUID, yyyymm: str, avgs: dict[uuid.UUID, Decimal]
) -> list[Any]:
    """(商品, 種類, 原因, 工單, 存貨金額增減)：領料、退料另依工單分組，其他異動的工單為 null。"""
    start, end = docs.month_range(yyyymm)
    return list(
        db.execute(
            text(
                f"SELECT m.item_id, m.move_kind, m.reason, d.work_order_id, "
                f"sum(sign(m.qty) * {COST_EXPR}) "
                f"FROM inv_move m JOIN {AVG_TABLE} ON a.item_id = m.item_id "
                f"{wo_cost.move_work_order_join('d')} "
                "WHERE m.workspace_id = :c AND m.doc_date >= :s AND m.doc_date < :e "
                "AND m.move_kind = ANY(:kinds) "
                "GROUP BY m.item_id, m.move_kind, m.reason, d.work_order_id"
            ),
            {"c": company_id, "s": start, "e": end, "kinds": list(AVG_COSTED), **avg_params(avgs)},
        ).all()
    )


def _last_outflows(
    db: Session, company_id: uuid.UUID, yyyymm: str, item_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, str, str | None, uuid.UUID | None]]:
    """每項商品當月最後一筆出庫（依 `doc_date`、`id`）：(異動 id, 種類, 原因, 領料的工單)。"""
    if not item_ids:
        return {}
    start, end = docs.month_range(yyyymm)
    rows = db.execute(
        text(
            "SELECT DISTINCT ON (m.item_id) m.item_id, m.id, m.move_kind, m.reason, "
            f"d.work_order_id FROM inv_move m {wo_cost.move_work_order_join('d')} "
            "WHERE m.workspace_id = :c AND m.doc_date >= :s AND m.doc_date < :e AND m.qty < 0 "
            "AND m.move_kind = ANY(:kinds) AND m.item_id = ANY(:items) "
            "ORDER BY m.item_id, m.doc_date DESC, m.id DESC"
        ),
        {"c": company_id, "s": start, "e": end, "kinds": list(OUT), "items": item_ids},
    ).all()
    return {r[0]: (int(r[1]), r[2], r[3], r[4]) for r in rows}


def _ending_qty_by_kind(
    db: Session, company_id: uuid.UUID, yyyymm: str, item_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Decimal]]:
    """月底每項商品依倉庫類型的數量（全部歷史異動）。"""
    if not item_ids:
        return {}
    _, end = docs.month_range(yyyymm)
    rows = db.execute(
        text(
            "SELECT m.item_id, w.kind, sum(m.qty) FROM inv_move m "
            "JOIN inv_warehouse w ON w.workspace_id = m.workspace_id AND w.id = m.warehouse_id "
            "WHERE m.workspace_id = :c AND m.doc_date < :e AND m.item_id = ANY(:items) "
            "GROUP BY m.item_id, w.kind"
        ),
        {"c": company_id, "e": end, "items": item_ids},
    ).all()
    out: dict[uuid.UUID, dict[str, Decimal]] = {}
    for item_id, kind, qty in rows:
        out.setdefault(item_id, {})[kind] = Decimal(qty)
    return out


def _items(db: Session, company_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, Any]:
    if not ids:
        return {}
    rows = db.execute(
        text(
            "SELECT id, code, name, item_type FROM inv_item "
            "WHERE workspace_id = :c AND id = ANY(:items)"
        ),
        {"c": company_id, "items": ids},
    ).all()
    return {r[0]: r for r in rows}


# --- 計算 -------------------------------------------------------------------------------


def _average(cost: ItemCost, prior_avg: Decimal | None, needs_cost: bool) -> Decimal:
    with decimal_context():
        qty = cost.open_qty + cost.in_valued_qty
        if qty > 0:
            value = Decimal(cost.open_value + cost.in_valued_value)
            avg = (value / qty).quantize(AVG_PLACES, rounding=ROUND_HALF_UP)
            if avg < 0:
                cost.warning = notices.NEGATIVE_AVG_COST
            return avg
    if prior_avg is not None:
        if prior_avg < 0:
            cost.warning = notices.NEGATIVE_AVG_COST
        return prior_avg
    if needs_cost:
        cost.warning = notices.NO_COST_DATA
    return _ZERO


def _allocate_ending(cost: ItemCost, by_kind: dict[str, Decimal]) -> None:
    """期末存貨依倉庫類型；尾差放在數量最大的類型（同量時依類型順序）。"""
    out = {k: 0 for k in WAREHOUSE_KINDS}
    with decimal_context():
        for kind in WAREHOUSE_KINDS:
            out[kind] = round_half_up(by_kind.get(kind, _ZERO) * cost.avg)
    biggest = max(WAREHOUSE_KINDS, key=lambda k: (by_kind.get(k, _ZERO), -WAREHOUSE_KINDS.index(k)))
    out[biggest] += cost.end_value - sum(out.values())
    cost.ending_by_kind = out


def _not_ready(reason: str) -> Problem:
    return Problem(409, "period_not_ready", reason, detail={"reasons": [reason]})


def _levels(db: Session, company_id: uuid.UUID, inputs: wo_cost.Inputs) -> dict[uuid.UUID, int]:
    """低階碼；沒有工單時全部同一層。工單用料形成循環時 409 `period_not_ready`。"""
    if not inputs.orders:
        return {}
    edges = wo_cost.edges(db, company_id, inputs)
    try:
        return graph.levels(edges)
    except ValueError:
        reason = wo_cost.cycle_reason(db, company_id, inputs) or "工單用料形成循環"
        raise _not_ready(reason) from None


def _run(
    db: Session,
    company_id: uuid.UUID,
    yyyymm: str,
    prior: dict[uuid.UUID, tuple[Decimal, int, Decimal]],
    month_rows: list[Any],
    inputs: wo_cost.Inputs,
    levels: dict[uuid.UUID, int],
    alloc: wo_cost.Allocation,
    conversion: tuple[int, int],
) -> MonthCost:
    """依低階碼由低到高：每一層先算工單（完工入庫成本加到主件），再算這一層商品的成本。"""
    ids = {r[0] for r in month_rows} | {i for i, (q, v, _a) in prior.items() if q != 0 or v != 0}
    info = _items(db, company_id, sorted(ids))
    items: dict[uuid.UUID, ItemCost] = {}
    for item_id in ids:
        _id, code, name, item_type = info[item_id]
        cost = ItemCost(item_id=item_id, code=code, name=name, item_type=item_type)
        if item_id in prior:
            cost.open_qty, cost.open_value, _ = prior[item_id]
        items[item_id] = cost
    needs_cost: set[uuid.UUID] = set()
    for item_id, kind, reason, qty, inflow in month_rows:
        cost = items[item_id]
        q = Decimal(qty)
        cost.qty_by_kind[kind] = cost.qty_by_kind.get(kind, _ZERO) + q
        if kind in VALUED:
            cost.in_valued_qty += q
            value = int(inflow or 0)
            cost.in_valued_value += value
            cost.value_by_kind[(kind, reason)] = cost.value_by_kind.get((kind, reason), 0) + value
        elif kind in PRODUCED:
            cost.in_valued_qty += q
            cost.value_by_kind.setdefault((kind, reason), 0)
        elif kind in AVG_COSTED:
            needs_cost.add(item_id)
            if kind in AVG_IN:
                cost.in_avg_qty += q
            else:
                cost.out_qty -= q

    def avg_of(item_id: uuid.UUID) -> Decimal:
        if item_id in items:
            return items[item_id].avg
        return prior[item_id][2] if item_id in prior else _ZERO

    item_levels: dict[int, list[uuid.UUID]] = {}
    for item_id in sorted(items, key=str):
        item_levels.setdefault(levels.get(item_id, 0), []).append(item_id)
    wo_levels: dict[int, list[wo_cost.WoInput]] = {}
    for wo in inputs.sorted_orders():
        wo_levels.setdefault(levels.get(wo.item_id, 0), []).append(wo)
    # 工單 → 材料 → 本月投入（領料 − 退料，分）
    material: dict[uuid.UUID, dict[uuid.UUID, int]] = {}
    results: list[wo_cost.WoResult] = []
    month_end = wo_cost.month_end(yyyymm)
    for level in sorted(set(item_levels) | set(wo_levels)):
        for wo in wo_levels.get(level, []):
            result = wo_cost.settle(wo, material.get(wo.id, {}), alloc, avg_of, month_end)
            results.append(result)
            produced = sum(wo_cost.total(cols) for cols in result.receipt_out.values())
            if wo.receipts and wo.item_id in items:
                cost = items[wo.item_id]
                cost.in_valued_value += produced
                key = (FG_RECEIPT, None)
                cost.value_by_kind[key] = cost.value_by_kind.get(key, 0) + produced
        level_items = item_levels.get(level, [])
        for item_id in level_items:
            prior_avg = prior[item_id][2] if item_id in prior else None
            items[item_id].avg = _average(items[item_id], prior_avg, item_id in needs_cost)
        costed_avgs = {i: items[i].avg for i in level_items if i in needs_cost}
        for item_id, kind, reason, wo_id, value in (
            _costed(db, company_id, yyyymm, costed_avgs) if costed_avgs else []
        ):
            cost = items[item_id]
            v = int(value)
            cost.value_by_kind[(kind, reason)] = cost.value_by_kind.get((kind, reason), 0) + v
            if kind in AVG_IN:
                cost.in_avg_value += v
            else:
                cost.out_value -= v
            if wo_id is not None:
                bucket = material.setdefault(wo_id, {})
                bucket[item_id] = bucket.get(item_id, 0) - v
        for item_id in level_items:
            cost = items[item_id]
            cost.end_qty = cost.open_qty + cost.in_valued_qty + cost.in_avg_qty - cost.out_qty
            cost.end_value = (
                cost.open_value + cost.in_valued_value + cost.in_avg_value - cost.out_value
            )
        residual_ids = [i for i in level_items if items[i].end_qty == 0 and items[i].end_value]
        for item_id, (move_id, kind, reason, wo_id) in _last_outflows(
            db, company_id, yyyymm, residual_ids
        ).items():
            cost = items[item_id]
            delta = cost.end_value
            cost.residual = (move_id, delta)
            cost.value_by_kind[(kind, reason)] -= delta
            cost.out_value += delta
            cost.end_value = 0
            if wo_id is not None:
                bucket = material.setdefault(wo_id, {})
                bucket[item_id] = bucket.get(item_id, 0) + delta
    by_kind = _ending_qty_by_kind(db, company_id, yyyymm, sorted(items))
    for item_id, cost in items.items():
        _allocate_ending(cost, by_kind.get(item_id, {}))
    orders = sorted(
        (r for r in results if r.has_cost()), key=lambda r: (r.input.doc_no, str(r.input.id))
    )
    production = wo_cost.Production(conversion[0], conversion[1], alloc, orders)
    return MonthCost(yyyymm=yyyymm, items=items, production=production)


def compute(
    db: Session,
    company_id: uuid.UUID,
    yyyymm: str,
    item_ids: list[uuid.UUID] | None = None,
    *,
    labor_minor: int = 0,
    overhead_minor: int = 0,
) -> MonthCost:
    """`yyyymm` 的成本計算（不寫入）。`item_ids` 只算這些商品（明細鑽取用；其中有完工入庫的
    商品時整月計算，因為入庫成本要逐層算出）。`labor_minor`、`overhead_minor` 是本月直接人工與
    製造費用（分）。"""
    month_rows = _month_rows(db, company_id, yyyymm, item_ids)
    if item_ids is not None and any(r[1] in PRODUCED for r in month_rows):
        full = compute(
            db, company_id, yyyymm, labor_minor=labor_minor, overhead_minor=overhead_minor
        )
        wanted = set(item_ids)
        items = {i: c for i, c in full.items.items() if i in wanted}
        return MonthCost(yyyymm=yyyymm, items=items, production=full.production)
    prior = _prior(db, company_id, yyyymm, item_ids)
    if item_ids is None:
        inputs = wo_cost.load(db, company_id, yyyymm)
    else:
        inputs = wo_cost.Inputs(yyyymm, {})
    levels = _levels(db, company_id, inputs)
    conversion = (labor_minor, overhead_minor)
    weights: dict[uuid.UUID, int] | None = None
    if wo_cost.basis_of(inputs, labor_minor, overhead_minor) == wo_cost.MATERIAL:
        # 材料成本比例：先不分攤工費算一次，取各工單本月的材料成本當權重
        first = _run(
            db, company_id, yyyymm, prior, month_rows, inputs, levels, wo_cost.Allocation(), (0, 0)
        )
        weights = {r.input.id: r.in_["material"] for r in first.production.orders}
    alloc = wo_cost.allocate(inputs, labor_minor, overhead_minor, weights)
    return _run(db, company_id, yyyymm, prior, month_rows, inputs, levels, alloc, conversion)


# --- 事件 payload -------------------------------------------------------------------------


def _by_type() -> dict[str, int]:
    return {t: 0 for t in ITEM_TYPES}


def event_payload(month: MonthCost) -> dict[str, Any]:
    """`cost.period_closed` 的 payload（金額全部是分）。

    `cogs.store_sale` 是門市銷售扣掉門市退貨的淨額；`sales_returns` 是銷貨退回入庫的成本；
    `adjustments` 的 `count_gain` 為增加、`count_loss`、`scrap`、`sample` 為減少（都是正數），
    `other` 是調整（其他原因）的淨額，存貨增加為正。

    製造（全部是分）：`issue_minor` 是全部工單的材料投入（領料 − 退料），`issue_by_type` 依被領用
    材料的種類；`labor_minor`、`overhead_minor` 是實際分攤出去的合計；`subcontract_minor` 是委外
    加工費；`fg_receipt_minor` 是完工入庫轉出合計，`fg_receipt_by_type` 依主件的種類；
    `production_loss_minor`、`wip_opening_minor`、`wip_ending_minor`。恆等式：
    `wip_opening + issue + labor + overhead + subcontract − fg_receipt − production_loss
    == wip_ending`。"""
    shipment, store_sale, sales_returns = _by_type(), _by_type(), _by_type()
    adjustments = {reason: _by_type() for reason in ADJUST_REASONS}
    ending = {t: {k: 0 for k in WAREHOUSE_KINDS} for t in ITEM_TYPES}
    for cost in month.items.values():
        t = cost.item_type
        if t not in ending:
            continue
        for (kind, reason), value in cost.value_by_kind.items():
            if kind == "shipment":
                shipment[t] -= value
            elif kind in ("store_sale", "store_return"):
                store_sale[t] -= value
            elif kind == "sales_return":
                sales_returns[t] += value
            elif kind == "count_gain":
                adjustments["count_gain"][t] += value
            elif kind == "count_loss":
                adjustments["count_loss"][t] -= value
            elif kind in ("adjust_in", "adjust_out") and reason is not None:
                if reason == "other":
                    adjustments["other"][t] += value
                else:
                    adjustments[reason][t] -= value
        for kind, value in cost.ending_by_kind.items():
            ending[t][kind] += value
    issue_by_type, fg_by_type = _by_type(), _by_type()
    keys = ("issue", "labor", "overhead", "subcontract", "fg", "loss", "open", "end")
    sums = dict.fromkeys(keys, 0)
    for order in month.production.orders:
        for item_id, value in order.material_by_item.items():
            cost = month.items.get(item_id)
            if cost is not None and cost.item_type in issue_by_type:
                issue_by_type[cost.item_type] += value
        fg = wo_cost.total(order.out)
        if order.input.item_type in fg_by_type:
            fg_by_type[order.input.item_type] += fg
        sums["issue"] += order.in_["material"]
        sums["labor"] += order.in_["labor"]
        sums["overhead"] += order.in_["overhead"]
        sums["subcontract"] += order.in_["subcontract"]
        sums["fg"] += fg
        sums["loss"] += order.loss
        sums["open"] += wo_cost.total(order.input.open)
        sums["end"] += wo_cost.total(order.end)
    return {
        "schema": 1,
        "yyyymm": month.yyyymm,
        "cogs": {"shipment": shipment, "store_sale": store_sale},
        "sales_returns": sales_returns,
        "adjustments": adjustments,
        "ending_inventory": ending,
        "issue_minor": sums["issue"],
        "issue_by_type": issue_by_type,
        "fg_receipt_minor": sums["fg"],
        "fg_receipt_by_type": fg_by_type,
        "subcontract_minor": sums["subcontract"],
        "production_loss_minor": sums["loss"],
        "wip_opening_minor": sums["open"],
        "wip_ending_minor": sums["end"],
        "labor_minor": sums["labor"],
        "overhead_minor": sums["overhead"],
    }
