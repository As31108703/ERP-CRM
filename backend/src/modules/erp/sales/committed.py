"""訂單的已承諾量（子專案 2 §5.4「可售量」、§5.13）。

匯入本模組即以 `availability.register_committed("sales.orders", …)` 登記：已確認與部分出貨的
訂單，每一列「數量 − 已出貨」依 (商品, 倉庫) 合計；明細沒指定倉庫時用訂單的出貨倉；組合商品依
明細存下的 `bundle_snapshot` 展開到單品。勞務不會被問到（可售量不含勞務）。
"""

import uuid
from decimal import Decimal

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.inventory import availability, bundles

NAME = "sales.orders"
_OPEN = ("confirmed", "partially_shipped")
_SQL = text(
    "SELECT l.item_id, COALESCE(l.warehouse_id, o.warehouse_id), l.qty - l.shipped_qty, "
    "l.bundle_snapshot "
    "FROM sal_order_line l "
    "JOIN sal_order o ON o.workspace_id = l.workspace_id AND o.id = l.doc_id "
    "WHERE l.workspace_id = :c AND o.status = ANY(:open) AND l.line_kind = 'item' "
    "AND l.qty > l.shipped_qty "
    "AND (l.item_id = ANY(:items) OR l.bundle_snapshot IS NOT NULL)"
)


def committed(
    db: Session,
    company_id: uuid.UUID,
    item_ids: list[uuid.UUID],
    warehouse_ids: list[uuid.UUID] | None,
) -> dict[tuple[uuid.UUID, uuid.UUID], Decimal]:
    wanted = set(item_ids)
    houses = set(warehouse_ids) if warehouse_ids is not None else None
    out: dict[tuple[uuid.UUID, uuid.UUID], Decimal] = {}
    if not wanted:
        return out
    rows = db.execute(_SQL, {"c": company_id, "open": list(_OPEN), "items": list(wanted)}).all()
    for item_id, house, remaining, snapshot in rows:
        if houses is not None and house not in houses:
            continue
        parts = bundles.expand(snapshot, Decimal(remaining)) if snapshot else []
        if not snapshot:
            parts = [(item_id, Decimal(remaining))]
        for single, qty in parts:
            if single in wanted:
                key = (single, house)
                out[key] = out.get(key, Decimal(0)) + qty
    return out


availability.register_committed(NAME, committed)
