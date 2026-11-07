"""給其他子專案呼叫的採購介面（子專案 2 §5.5、§5.9）。

都在呼叫方的命令交易內執行（或只讀取），本身不檢查角色權限。

- `open_order_supply(db, company_id) -> list[OpenSupply]`：已確認、部分進貨的採購單每一列尚未
  進貨的**庫存數量**（`stock_qty − received_qty`，大於 0 的才列），日期是明細的 `expected_date`；
  只算 nettable 倉庫的明細與還沒決定倉庫的明細（與可售量、在庫量的範圍一致）；給了
  `item_ids` 時只查這些商品。
- `draft_order_supply(db, company_id) -> list[OpenSupply]`：同上，但只算草稿採購單（補貨建議把
  草稿算進在途；物料需求規劃不計入，只在建議旁列出單號）。
- `create_draft_orders(ctx, lines, *, source_kind=None, source_id=None, warehouse_id=None)`：
  依供應商（照第一次出現的順序）各建立一張採購單草稿，回傳各張的 id（與 HTTP
  `po.create` 同一套邏輯與檢查）。`warehouse_id` 是採購單的表頭倉庫，沒給時依供應商預設倉庫 →
  公司唯一的倉庫，都沒有時明細的倉庫留空。補貨建議轉單與物料需求規劃轉單共用。
"""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.purchasing import orders
from src.platform.context import CommandContext

__all__ = [
    "DraftPoLine",
    "OpenSupply",
    "create_draft_orders",
    "draft_order_supply",
    "open_order_supply",
]

OPEN_STATUSES = (orders.CONFIRMED, orders.PARTIAL)
DRAFT_STATUSES = ("draft",)


@dataclass(frozen=True)
class OpenSupply:
    item_id: uuid.UUID
    qty: Decimal
    due_date: date | None
    doc_no: str


@dataclass(frozen=True)
class DraftPoLine:
    """採購單草稿的一列。`item_id`、`supplier_id`、`qty` 也可以是使用者送來的原始值（補貨建議），
    檢查一律由 `po.create` 的邏輯做；`expected_date` 是預計到貨日。"""

    item_id: uuid.UUID | str
    supplier_id: uuid.UUID | str
    qty: Decimal | str
    expected_date: date | None = None


_SUPPLY = (
    "SELECT l.item_id, GREATEST(l.stock_qty - l.received_qty, 0), l.expected_date, o.doc_no "
    "FROM pur_order_line l JOIN pur_order o ON o.workspace_id = l.workspace_id AND o.id = l.doc_id "
    "LEFT JOIN inv_warehouse w ON w.workspace_id = l.workspace_id AND w.id = l.warehouse_id "
    "WHERE l.workspace_id = :c AND o.status = ANY(:statuses) "
    "AND l.stock_qty > l.received_qty AND (l.warehouse_id IS NULL OR w.nettable) "
)
_ORDER = "ORDER BY o.seq, l.line_no"
_ALL = text(_SUPPLY + _ORDER)
_SOME = text(_SUPPLY + "AND l.item_id = ANY(:items) " + _ORDER)


def _supply(
    db: Session,
    company_id: uuid.UUID,
    statuses: tuple[str, ...],
    item_ids: list[uuid.UUID] | None,
) -> list[OpenSupply]:
    params: dict[str, object] = {"c": company_id, "statuses": list(statuses)}
    if item_ids is not None:
        if not item_ids:
            return []
        params["items"] = list(item_ids)
    rows = db.execute(_ALL if item_ids is None else _SOME, params).all()
    return [
        OpenSupply(item_id=item, qty=Decimal(qty), due_date=due, doc_no=no)
        for item, qty, due, no in rows
    ]


def open_order_supply(
    db: Session, company_id: uuid.UUID, *, item_ids: list[uuid.UUID] | None = None
) -> list[OpenSupply]:
    return _supply(db, company_id, OPEN_STATUSES, item_ids)


def draft_order_supply(
    db: Session, company_id: uuid.UUID, *, item_ids: list[uuid.UUID] | None = None
) -> list[OpenSupply]:
    return _supply(db, company_id, DRAFT_STATUSES, item_ids)


def _plain(value: Any) -> Any:
    return str(value) if isinstance(value, (uuid.UUID, Decimal)) else value


def create_draft_orders(
    ctx: CommandContext,
    lines: list[DraftPoLine],
    *,
    source_kind: str | None = None,
    source_id: uuid.UUID | None = None,
    warehouse_id: uuid.UUID | str | None = None,
) -> list[uuid.UUID]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for line in lines:
        row: dict[str, Any] = {"item_id": _plain(line.item_id), "qty": _plain(line.qty)}
        if line.expected_date is not None:
            row["expected_date"] = line.expected_date.isoformat()
        groups.setdefault(str(line.supplier_id), []).append(row)
    out: list[uuid.UUID] = []
    for supplier, rows in groups.items():
        body: dict[str, Any] = {"supplier_id": supplier, "lines": rows}
        if warehouse_id not in (None, ""):
            body["warehouse_id"] = _plain(warehouse_id)
        doc_id = orders.create(ctx, body, source_kind=source_kind, source_id=source_id)
        out.append(uuid.UUID(doc_id))
    return out
