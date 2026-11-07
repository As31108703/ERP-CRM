"""可售量（子專案 2 §5.4「可售量」，藍圖 #54）。

- 在庫量 = `inv_balance.qty`，只計 `nettable` 倉庫（可再以 `warehouse_ids` 限定）；
- 已承諾量由其他模組以 `register_committed(name, fn)` 提供（銷售訂單在 Task 10 登記），
  `fn(db, company_id, item_ids, warehouse_ids) -> {(item_id, warehouse_id): qty}`；
- 可售量 = 在庫量 − 已承諾量；組合商品 = 各組成「可售量 ÷ 每組數量」的最小值，無條件捨去到整數組；
- 勞務（`service`）與找不到的商品不在結果中（呼叫端以 `.get` 取值）。

變動通知：寫入庫存異動的地方呼叫 `mark_changed(ctx, item_ids)` 記下受影響的商品（存在這個命令的
Session 上）；每個過帳、作廢、訂單確認與作廢的 handler 最後呼叫 `emit_changed(ctx, doc)`，有變動時
寫一筆 `inventory.available_changed`（`{"item_ids": [...]}`，含受影響單品所屬的組合商品），
沒有變動時不寫。同一個命令呼叫兩次只寫一筆。
"""

import uuid
from collections.abc import Callable, Iterable
from datetime import date
from decimal import ROUND_FLOOR, Decimal

from sqlalchemy import select, text
from sqlmodel import Session

from src.modules.erp.inventory import bundles
from src.modules.erp.inventory.entity import BundleLineRow, ItemRow
from src.platform import events
from src.platform.context import CommandContext
from src.platform.events import DocRef

EVENT_TYPE = "inventory.available_changed"
_CHANGED_KEY = "inventory_available_changed"
_ZERO = Decimal(0)

CommittedFn = Callable[
    [Session, uuid.UUID, list[uuid.UUID], list[uuid.UUID] | None],
    dict[tuple[uuid.UUID, uuid.UUID], Decimal],
]
_COMMITTED: dict[str, CommittedFn] = {}


def register_committed(name: str, fn: CommittedFn) -> None:
    """登記已承諾量的來源。同名重複登記時取代原本的設定。"""
    _COMMITTED[name] = fn


def unregister_committed(name: str) -> None:
    _COMMITTED.pop(name, None)


def _nettable_warehouses(
    db: Session, company_id: uuid.UUID, warehouse_ids: list[uuid.UUID] | None
) -> set[uuid.UUID]:
    rows = db.execute(
        text("SELECT id FROM inv_warehouse WHERE workspace_id = :c AND nettable"),
        {"c": company_id},
    ).scalars()
    out = set(rows)
    if warehouse_ids is not None:
        out &= set(warehouse_ids)
    return out


def _on_hand(
    db: Session, company_id: uuid.UUID, item_ids: list[uuid.UUID], warehouses: set[uuid.UUID]
) -> dict[uuid.UUID, Decimal]:
    if not item_ids or not warehouses:
        return {}
    rows = db.execute(
        text(
            "SELECT item_id, sum(qty) FROM inv_balance WHERE workspace_id = :c "
            "AND item_id = ANY(:items) AND warehouse_id = ANY(:houses) GROUP BY item_id"
        ),
        {"c": company_id, "items": item_ids, "houses": list(warehouses)},
    ).all()
    return {item: Decimal(qty) for item, qty in rows}


def on_hand(
    db: Session, company_id: uuid.UUID, item_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Decimal]:
    """在庫量（只計 nettable 倉庫），依商品合計；不扣已承諾量（物料需求規劃用）。"""
    return _on_hand(db, company_id, item_ids, _nettable_warehouses(db, company_id, None))


def committed(
    db: Session,
    company_id: uuid.UUID,
    item_ids: list[uuid.UUID],
    warehouse_ids: list[uuid.UUID] | None = None,
) -> dict[uuid.UUID, Decimal]:
    """已承諾量（只計 nettable 倉庫），依商品合計。"""
    warehouses = _nettable_warehouses(db, company_id, warehouse_ids)
    return _committed(db, company_id, item_ids, warehouse_ids, warehouses)


def _committed(
    db: Session,
    company_id: uuid.UUID,
    item_ids: list[uuid.UUID],
    warehouse_ids: list[uuid.UUID] | None,
    warehouses: set[uuid.UUID],
) -> dict[uuid.UUID, Decimal]:
    out: dict[uuid.UUID, Decimal] = {}
    if not item_ids:
        return out
    for fn in _COMMITTED.values():
        for (item, warehouse), qty in fn(db, company_id, item_ids, warehouse_ids).items():
            if warehouse in warehouses:
                out[item] = out.get(item, _ZERO) + Decimal(qty)
    return out


def available(
    db: Session,
    company_id: uuid.UUID,
    item_ids: list[uuid.UUID],
    warehouse_ids: list[uuid.UUID] | None = None,
) -> dict[uuid.UUID, Decimal]:
    """可售量，見模組說明。"""
    wanted = list(dict.fromkeys(item_ids))
    if not wanted:
        return {}
    rows = db.execute(
        select(ItemRow.id, ItemRow.item_type).where(
            ItemRow.workspace_id == company_id, ItemRow.id.in_(wanted)
        )
    ).all()
    types = {item: kind for item, kind in rows}
    bundle_ids = [i for i in wanted if types.get(i) == "bundle"]
    parts: dict[uuid.UUID, list[tuple[uuid.UUID, Decimal]]] = {b: [] for b in bundle_ids}
    if bundle_ids:
        for line in db.execute(
            select(BundleLineRow)
            .where(BundleLineRow.workspace_id == company_id)
            .where(BundleLineRow.bundle_item_id.in_(bundle_ids))
        ).scalars():
            parts[line.bundle_item_id].append((line.component_item_id, line.qty))
    singles = {i for i in wanted if types.get(i) in bundles.STOCKED_TYPES}
    singles |= {c for lines in parts.values() for c, _ in lines}
    single_ids = sorted(singles)
    warehouses = _nettable_warehouses(db, company_id, warehouse_ids)
    hand = _on_hand(db, company_id, single_ids, warehouses)
    promised = _committed(db, company_id, single_ids, warehouse_ids, warehouses)
    per_item = {i: hand.get(i, _ZERO) - promised.get(i, _ZERO) for i in single_ids}
    out: dict[uuid.UUID, Decimal] = {}
    for item in wanted:
        kind = types.get(item)
        if kind in bundles.STOCKED_TYPES:
            out[item] = per_item[item]
        elif kind == "bundle":
            sets = [
                (per_item[c] / per).to_integral_value(rounding=ROUND_FLOOR)
                for c, per in parts[item]
            ]
            out[item] = min(sets) if sets else _ZERO
    return out


# --- 變動通知 ---------------------------------------------------------------------------


def mark_changed(ctx: CommandContext, item_ids: Iterable[uuid.UUID]) -> None:
    changed: set[uuid.UUID] = ctx.db.info.setdefault(_CHANGED_KEY, set())
    changed.update(item_ids)


def emit_changed(
    ctx: CommandContext, doc: DocRef | None, *, occurred_on: date | None = None
) -> None:
    """本命令有變動時寫一筆 `inventory.available_changed`；`occurred_on` 傳單據日期。"""
    changed: set[uuid.UUID] = ctx.db.info.pop(_CHANGED_KEY, set())
    if not changed:
        return
    company = ctx.require_workspace()
    affected = changed | bundles.bundles_containing(ctx.db, company.id, changed)
    events.emit(
        ctx,
        EVENT_TYPE,
        doc,
        {"item_ids": sorted(str(i) for i in affected)},
        occurred_on=occurred_on,
    )


def committed_by_warehouse(
    db: Session,
    company_id: uuid.UUID,
    item_ids: list[uuid.UUID],
    warehouse_ids: list[uuid.UUID] | None = None,
) -> dict[tuple[uuid.UUID, uuid.UUID], Decimal]:
    """已承諾量依 (商品, 倉庫)（不限 nettable，給庫存頁逐倉顯示）。"""
    out: dict[tuple[uuid.UUID, uuid.UUID], Decimal] = {}
    if not item_ids:
        return out
    for fn in _COMMITTED.values():
        for key, qty in fn(db, company_id, item_ids, warehouse_ids).items():
            if warehouse_ids is None or key[1] in warehouse_ids:
                out[key] = out.get(key, _ZERO) + Decimal(qty)
    return out
