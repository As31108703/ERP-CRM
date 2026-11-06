"""庫存帳（子專案 2 §5.3「庫存帳」）：寫入庫存異動與餘額的唯一入口。

- `post_moves(ctx, moves, allow_negative=False)`：寫入 `inv_move`，並以
  `INSERT … ON CONFLICT DO UPDATE` 更新 `inv_balance(item, warehouse, lot_key)`；更新後任何一列
  小於 0（而且這次是扣減）且 `allow_negative=False` 時 409 `stock_insufficient`，整個命令回滾。
  公司列鎖讓同一家公司的寫入依序執行，所以以更新後的值判斷即可，不會互相穿插。
  組合商品與勞務不能直接寫入（409 `bundle_not_stocked`、`item_not_stocked`）；批號商品必須帶
  `lot_id`、非批號商品不能帶、批號必須屬於該商品，否則 422 `lot_mismatch`（程式錯誤的訊號）。
- `reverse_moves(ctx, doc_kind, doc_id)`：作廢用，以原單據日期寫入反向異動，`reverses_move_id`
  指回原異動（每筆異動只能被沖回一次，資料庫唯一索引保證）。
- 補登過去月份的出庫：單據月份月底的在庫數量（含這次）小於 0 時照常寫入，寫入回應帶
  `month_end_negative` 提醒（見 `_month_end_check`）；
- `on_hand(db, company_id, item_id, warehouse_id, lot_id=None)`：`lot_id` 為 None 時是該倉所有批號
  的合計（非批號商品就是那一列）。
"""

import calendar
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import insert, select, text
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.common import notices
from src.modules.erp.common.qty import QTY_PLACES, format_qty
from src.modules.erp.inventory import availability
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.modules.erp.inventory.ledger_entity import LotRow, MoveRow
from src.platform.context import CommandContext
from src.platform.events import TAIPEI

MOVE_KINDS = frozenset(
    {
        "receipt",
        "purchase_return",
        "shipment",
        "sales_return",
        "store_sale",
        "store_return",
        "transfer_out",
        "transfer_in",
        "count_gain",
        "count_loss",
        "adjust_in",
        "adjust_out",
        "opening",
        "issue",
        "material_return",
        "fg_receipt",
        "subcontract_out",
        "subcontract_in",
    }
)
_QUANTUM = Decimal(1).scaleb(-QTY_PLACES)


@dataclass
class MoveIn:
    item_id: uuid.UUID
    warehouse_id: uuid.UUID
    qty: Decimal
    move_kind: str
    doc_kind: str
    doc_id: uuid.UUID
    doc_line_id: uuid.UUID | None
    doc_date: date
    lot_id: uuid.UUID | None = None
    inflow_value_minor: int | None = None
    reason: str | None = None
    bundle_item_id: uuid.UUID | None = None
    reverses_move_id: int | None = None


def lot_key(lot_id: uuid.UUID | None) -> str:
    """`inv_balance.lot_key`：批號 id 的文字，沒有批號時為空字串。"""
    return str(lot_id) if lot_id is not None else ""


def bundle_not_stocked() -> Problem:
    return Problem(409, "bundle_not_stocked", "組合商品沒有自己的庫存，請改用組成的單品")


def item_not_stocked(name: str) -> Problem:
    return Problem(409, "item_not_stocked", f"『{name}』是勞務，沒有庫存，不能放進庫存單據")


def insufficient(
    db: Session,
    company_id: uuid.UUID,
    item_id: uuid.UUID,
    warehouse_id: uuid.UUID,
    on_hand: Decimal,
    requested: Decimal,
) -> Problem:
    """409 `stock_insufficient`：白話寫出倉庫、商品、目前數量與要扣的數量。"""
    item = db.get(ItemRow, {"workspace_id": company_id, "id": item_id})
    house = db.get(WarehouseRow, {"workspace_id": company_id, "id": warehouse_id})
    item_name = item.name if item is not None else ""
    unit = item.stock_unit if item is not None else ""
    house_name = house.name if house is not None else ""
    have, want = format_qty(on_hand), format_qty(requested)
    return Problem(
        409,
        "stock_insufficient",
        f"{house_name}的『{item_name}』只剩 {have} {unit}，這張要出 {want} {unit}。"
        f"可以先從其他倉庫調撥，或把數量改成 {have}。",
        detail={
            "warehouse_id": str(warehouse_id),
            "warehouse_name": house_name,
            "item_id": str(item_id),
            "item_name": item_name,
            "unit": unit,
            "on_hand": have,
            "requested": want,
        },
    )


_UPSERT = text(
    "INSERT INTO inv_balance (workspace_id, item_id, warehouse_id, lot_key, qty, updated_at) "
    "VALUES (:c, :i, :w, :k, :q, :now) "
    "ON CONFLICT (workspace_id, item_id, warehouse_id, lot_key) "
    "DO UPDATE SET qty = inv_balance.qty + EXCLUDED.qty, updated_at = EXCLUDED.updated_at "
    "RETURNING qty"
)


def lot_mismatch(message: str) -> Problem:
    """批號與商品的不變式不成立（呼叫端的程式錯誤，或商品設定在草稿建立後改變）。"""
    return Problem(422, "lot_mismatch", message)


def _check_items(ctx: CommandContext, company_id: uuid.UUID, moves: list[MoveIn]) -> None:
    """商品屬於這家公司且有庫存；批號商品必須帶批號、非批號商品不能帶，批號必須是這項商品的。"""
    item_ids = {m.item_id for m in moves}
    rows = ctx.db.execute(
        select(ItemRow.id, ItemRow.item_type, ItemRow.name, ItemRow.lot_tracked).where(
            ItemRow.workspace_id == company_id, ItemRow.id.in_(item_ids)
        )
    ).all()
    if {r[0] for r in rows} != item_ids:
        raise RuntimeError("庫存異動的商品不屬於這家公司")
    info = {r[0]: r for r in rows}
    for _id, kind, name, _lot in rows:
        if kind == "bundle":
            raise bundle_not_stocked()
        if kind == "service":
            raise item_not_stocked(name)
    lot_ids = {m.lot_id for m in moves if m.lot_id is not None}
    owners: dict[uuid.UUID, uuid.UUID] = {}
    if lot_ids:
        owners = dict(
            ctx.db.execute(
                select(LotRow.id, LotRow.item_id).where(
                    LotRow.workspace_id == company_id, LotRow.id.in_(lot_ids)
                )
            ).all()
        )
    for m in moves:
        _, _, name, tracked = info[m.item_id]
        if tracked and m.lot_id is None:
            raise lot_mismatch(f"『{name}』要管批號，庫存異動必須指定批號")
        if not tracked and m.lot_id is not None:
            raise lot_mismatch(f"『{name}』不管批號，庫存異動不能指定批號")
        if m.lot_id is not None and owners.get(m.lot_id) != m.item_id:
            raise lot_mismatch(f"指定的批號不是『{name}』的批號")


def post_moves(
    ctx: CommandContext, moves: list[MoveIn], *, allow_negative: bool = False
) -> list[int]:
    """寫入異動並更新餘額，回傳異動 id（與 `moves` 同順序）。見模組說明。"""
    if not moves:
        return []
    company = ctx.require_workspace()
    for m in moves:
        if m.move_kind not in MOVE_KINDS:
            raise ValueError(f"不認得的異動種類 {m.move_kind}")
        if m.qty == 0:
            raise ValueError("異動數量不能是 0")
    _check_items(ctx, company.id, moves)
    ctx.db.flush()
    table = MoveRow.__table__  # type: ignore[attr-defined]
    rows = [
        {
            "workspace_id": company.id,
            "item_id": m.item_id,
            "warehouse_id": m.warehouse_id,
            "lot_id": m.lot_id,
            "qty": Decimal(m.qty).quantize(_QUANTUM),
            "doc_date": m.doc_date,
            "doc_kind": m.doc_kind,
            "doc_id": m.doc_id,
            "doc_line_id": m.doc_line_id,
            "move_kind": m.move_kind,
            "reason": m.reason,
            "bundle_item_id": m.bundle_item_id,
            "reverses_move_id": m.reverses_move_id,
            "inflow_value_minor": m.inflow_value_minor,
            "cost_minor": None,
            "created_at": ctx.now,
        }
        for m in moves
    ]
    ids = list(
        ctx.db.execute(
            insert(table).returning(table.c.id, sort_by_parameter_order=True), rows
        ).scalars()
    )
    deltas: dict[tuple[uuid.UUID, uuid.UUID, str], Decimal] = {}
    for row in rows:
        key = (row["item_id"], row["warehouse_id"], lot_key(row["lot_id"]))
        deltas[key] = deltas.get(key, Decimal(0)) + row["qty"]
    for (item_id, warehouse_id, key), delta in deltas.items():
        result = Decimal(
            ctx.db.execute(
                _UPSERT,
                {
                    "c": company.id,
                    "i": item_id,
                    "w": warehouse_id,
                    "k": key,
                    "q": delta,
                    "now": ctx.now,
                },
            ).scalar_one()
        )
        if result < 0 and delta < 0 and not allow_negative:
            raise insufficient(ctx.db, company.id, item_id, warehouse_id, result - delta, -delta)
    _month_end_check(ctx, company.id, rows)
    availability.mark_changed(ctx, {m.item_id for m in moves})
    return ids


_MONTH_END_QTY = text(
    "SELECT COALESCE(sum(qty), 0) FROM inv_move WHERE workspace_id = :c AND item_id = :i "
    "AND warehouse_id = :w AND lot_id IS NOT DISTINCT FROM :l AND doc_date <= :d"
)


def _month_end_check(
    ctx: CommandContext, company_id: uuid.UUID, rows: list[dict[str, Any]]
) -> None:
    """補登過去月份的出庫：目前的餘額夠，但單據月份月底的在庫數量（含這次）小於 0 時，
    仍照常寫入，只在寫入回應加一則 `month_end_negative` 提醒（`notices`）。
    成本結算以月底數量計算，負數會讓該月的平均成本失真。"""
    this_month = ctx.now.astimezone(TAIPEI).date().replace(day=1)
    keys: set[tuple[uuid.UUID, uuid.UUID, uuid.UUID | None, date]] = set()
    for row in rows:
        day: date = row["doc_date"]
        if row["qty"] < 0 and day < this_month:
            month_end = day.replace(day=calendar.monthrange(day.year, day.month)[1])
            keys.add((row["item_id"], row["warehouse_id"], row["lot_id"], month_end))
    for item_id, warehouse_id, lot_id, month_end in sorted(keys, key=str):
        qty = Decimal(
            ctx.db.execute(
                _MONTH_END_QTY,
                {"c": company_id, "i": item_id, "w": warehouse_id, "l": lot_id, "d": month_end},
            ).scalar_one()
        )
        if qty >= 0:
            continue
        item = ctx.db.get(ItemRow, {"workspace_id": company_id, "id": item_id})
        house = ctx.db.get(WarehouseRow, {"workspace_id": company_id, "id": warehouse_id})
        lot = ctx.db.get(LotRow, {"workspace_id": company_id, "id": lot_id}) if lot_id else None
        notices.add(
            ctx,
            notices.month_end_negative(
                month=month_end.month,
                yyyymm=month_end.strftime("%Y%m"),
                item_id=str(item_id),
                item_name=item.name if item is not None else "",
                unit=item.stock_unit if item is not None else "",
                warehouse_id=str(warehouse_id),
                warehouse_name=house.name if house is not None else "",
                lot_no=lot.lot_no if lot is not None else None,
                qty=qty,
            ),
        )


def reversible_moves(
    db: Session, company_id: uuid.UUID, doc_kind: str, doc_id: object
) -> list[MoveRow]:
    """單據的原異動中尚未沖回的（依 id）。"""
    reversed_ids = (
        select(MoveRow.reverses_move_id)
        .where(MoveRow.workspace_id == company_id)
        .where(MoveRow.reverses_move_id.is_not(None))  # type: ignore[union-attr]
    )
    stmt = (
        select(MoveRow)
        .where(MoveRow.workspace_id == company_id)
        .where(MoveRow.doc_kind == doc_kind, MoveRow.doc_id == doc_id)
        .where(MoveRow.reverses_move_id.is_(None))  # type: ignore[union-attr]
        .where(MoveRow.id.not_in(reversed_ids))  # type: ignore[union-attr]
        .order_by(MoveRow.id)  # type: ignore[arg-type]
    )
    return list(db.execute(stmt).scalars())


def reverse_moves(
    ctx: CommandContext, doc_kind: str, doc_id: object, *, allow_negative: bool = False
) -> list[int]:
    """以原單據日期寫入反向異動，回傳新異動的 id。"""
    company = ctx.require_workspace()
    originals = reversible_moves(ctx.db, company.id, doc_kind, doc_id)
    return post_moves(
        ctx,
        [
            MoveIn(
                item_id=m.item_id,
                warehouse_id=m.warehouse_id,
                qty=-m.qty,
                move_kind=m.move_kind,
                doc_kind=m.doc_kind,
                doc_id=m.doc_id,
                doc_line_id=m.doc_line_id,
                doc_date=m.doc_date,
                lot_id=m.lot_id,
                inflow_value_minor=(
                    -m.inflow_value_minor if m.inflow_value_minor is not None else None
                ),
                reason=m.reason,
                bundle_item_id=m.bundle_item_id,
                reverses_move_id=m.id,
            )
            for m in originals
        ],
        allow_negative=allow_negative,
    )


def on_hand(
    db: Session,
    company_id: uuid.UUID,
    item_id: uuid.UUID,
    warehouse_id: uuid.UUID,
    lot_id: uuid.UUID | None = None,
) -> Decimal:
    sql = (
        "SELECT COALESCE(sum(qty), 0) FROM inv_balance WHERE workspace_id = :c "
        "AND item_id = :i AND warehouse_id = :w"
    )
    params: dict[str, object] = {"c": company_id, "i": item_id, "w": warehouse_id}
    if lot_id is not None:
        sql += " AND lot_key = :k"
        params["k"] = lot_key(lot_id)
    return Decimal(db.execute(text(sql), params).scalar_one())


def balances(
    db: Session, company_id: uuid.UUID, warehouse_id: uuid.UUID, item_ids: Iterable[uuid.UUID]
) -> dict[tuple[uuid.UUID, str], Decimal]:
    """該倉每個 (商品, lot_key) 的餘額。"""
    ids = list(item_ids)
    if not ids:
        return {}
    rows = db.execute(
        text(
            "SELECT item_id, lot_key, qty FROM inv_balance WHERE workspace_id = :c "
            "AND warehouse_id = :w AND item_id = ANY(:items)"
        ),
        {"c": company_id, "w": warehouse_id, "items": ids},
    ).all()
    return {(item, key): Decimal(qty) for item, key, qty in rows}
