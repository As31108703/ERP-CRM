"""訂單的已承諾量（子專案 2 §5.4「可售量」、§5.13）。

匯入本模組即以 `availability.register_committed("sales.orders", …)` 登記：已確認與部分出貨的
訂單，每一列「數量 − 已出貨」依 (商品, 倉庫) 合計；明細沒指定倉庫時用訂單的出貨倉；組合商品依
明細存下的 `bundle_snapshot` 展開到單品（逐列資料取自 `demand.open_demand`）。勞務不會被問到
（可售量不含勞務）。
"""

import uuid
from decimal import Decimal

from sqlmodel import Session

from src.modules.erp.inventory import availability
from src.modules.erp.sales import demand

NAME = "sales.orders"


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
    for row in demand.open_demand(db, company_id, item_ids=list(wanted)):
        if row.item_id not in wanted:
            continue
        if houses is not None and row.warehouse_id not in houses:
            continue
        key = (row.item_id, row.warehouse_id)
        out[key] = out.get(key, Decimal(0)) + row.qty
    return out


availability.register_committed(NAME, committed)
