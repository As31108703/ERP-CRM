"""訂單尚未出貨的需求（子專案 2 §5.4、§5.9），對外由 `sales.api` 匯出。

`open_demand(db, company_id, *, item_ids=None) -> list[OpenDemand]`：已確認與部分出貨的訂單，
每一列「數量 − 已出貨」（訂單數量就是庫存數量），組合商品依明細存下的 `bundle_snapshot` 展開成
單品；`due_date` 是訂單的交期 `delivery_date`，`warehouse_id` 是明細的倉庫（沒指定時用訂單的
出貨倉）。`item_ids` 只是縮小查詢範圍：展開後的單品仍可能不在其中，呼叫端自行過濾。
已承諾量（`committed`）與物料需求規劃都以它加總。

獨立成一個模組，是因為 `orders` 匯入時就要登記已承諾量，不能反過來匯入整個 `sales.api`。
"""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.inventory import bundles

OPEN = ("confirmed", "partially_shipped")


@dataclass(frozen=True)
class OpenDemand:
    item_id: uuid.UUID
    qty: Decimal
    due_date: date | None
    doc_no: str
    warehouse_id: uuid.UUID | None = None


_SQL = (
    "SELECT l.item_id, COALESCE(l.warehouse_id, o.warehouse_id), l.qty - l.shipped_qty, "
    "l.bundle_snapshot, o.delivery_date, o.doc_no "
    "FROM sal_order_line l "
    "JOIN sal_order o ON o.workspace_id = l.workspace_id AND o.id = l.doc_id "
    "WHERE l.workspace_id = :c AND o.status = ANY(:open) AND l.line_kind = 'item' "
    "AND l.qty > l.shipped_qty"
)
_ALL = text(_SQL + " ORDER BY o.seq, l.line_no")
_SOME = text(
    _SQL + " AND (l.item_id = ANY(:items) OR l.bundle_snapshot IS NOT NULL) "
    "ORDER BY o.seq, l.line_no"
)


def open_demand(
    db: Session, company_id: uuid.UUID, *, item_ids: list[uuid.UUID] | None = None
) -> list[OpenDemand]:
    params: dict[str, object] = {"c": company_id, "open": list(OPEN)}
    if item_ids is not None:
        if not item_ids:
            return []
        params["items"] = list(item_ids)
    rows = db.execute(_ALL if item_ids is None else _SOME, params).all()
    out: list[OpenDemand] = []
    for item_id, house, remaining, snapshot, due, doc_no in rows:
        parts = (
            bundles.expand(snapshot, Decimal(remaining))
            if snapshot
            else [(item_id, Decimal(remaining))]
        )
        out.extend(
            OpenDemand(item_id=single, qty=qty, due_date=due, doc_no=doc_no, warehouse_id=house)
            for single, qty in parts
        )
    return out
