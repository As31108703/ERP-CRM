"""給其他子專案呼叫的庫存主檔介面（藍圖 #55）。

- `normalize_code`、`normalize_barcode`：商品編號與條碼的正規化，所有比對共用。
- `match_items(ctx, codes, barcodes)`：以正規化後完全相符的權威鍵（編號、條碼）找商品，
  名稱相似不算；封存的商品視為找不到。
- `ItemRef`：比對結果；組合商品照常回傳（`item_type="bundle"`）。
- `available(db, company_id, item_ids, warehouse_ids=None)`（藍圖 #54）：可售量，見
  `availability`；`register_committed`、`emit_changed` 由銷售等模組直接從 `availability` 匯入。
- `default_warehouse_id(db, company_id)`：公司最早建立、未封存的一般倉庫（`kind = "warehouse"`，
  也就是建立公司時的「總倉」），工單的領料倉與入庫倉沒填時用它；沒有時 422 `warehouse_required`。
- `opening_value(db, company_id)`（藍圖 #18）：已過帳期初開帳單的取得成本（含作廢的反向），
  依 `item_type` 合計，單位分；不產生會計事件。
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlmodel import Session

from src.modules.erp.inventory import items
from src.modules.erp.inventory.availability import available
from src.modules.erp.inventory.codes import normalize_barcode, normalize_code
from src.modules.erp.inventory.doc_lines import warehouse_required
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.platform.context import CommandContext

__all__ = [
    "ItemInfo",
    "available",
    "default_warehouse_id",
    "opening_value",
    "ItemRef",
    "list_items",
    "match_items",
    "normalize_barcode",
    "normalize_code",
]


@dataclass(frozen=True)
class ItemRef:
    item_id: uuid.UUID
    item_type: str
    tax_type: str
    archived: bool


def _ref(row: ItemRow) -> ItemRef:
    return ItemRef(row.id, row.item_type, row.tax_type, row.archived_at is not None)


def match_items(
    ctx: CommandContext, codes: set[str], barcodes: set[str]
) -> dict[str, ItemRef | None]:
    """鍵是呼叫端傳入的原字串；編號與條碼各以自己的正規化規則完全相符比對。
    同一個字串同時出現在兩個集合時，先以編號比對，找不到再以條碼比對。"""
    company = ctx.require_workspace()
    code_keys = {s: normalize_code(s) for s in codes}
    barcode_keys = {s: normalize_barcode(s) for s in barcodes}
    by_code: dict[str, ItemRow] = {}
    by_barcode: dict[str, ItemRow] = {}
    wanted_codes = {k for k in code_keys.values() if k}
    wanted_barcodes = {k for k in barcode_keys.values() if k}
    base = select(ItemRow).where(ItemRow.workspace_id == company.id, ItemRow.archived_at.is_(None))
    if wanted_codes:
        for row in ctx.db.execute(base.where(ItemRow.code_key.in_(wanted_codes))).scalars():
            by_code[row.code_key] = row
    if wanted_barcodes:
        for row in ctx.db.execute(base.where(ItemRow.barcode.in_(wanted_barcodes))).scalars():
            by_barcode[row.barcode or ""] = row
    out: dict[str, ItemRef | None] = {}
    for s, key in code_keys.items():
        row = by_code.get(key) if key else None
        out[s] = _ref(row) if row is not None else None
    for s, key in barcode_keys.items():
        if out.get(s) is not None:
            continue
        row = by_barcode.get(key) if key else None
        out[s] = _ref(row) if row is not None else None
    return out


@dataclass(frozen=True)
class ItemInfo:
    item_id: uuid.UUID
    code: str
    barcode: str | None
    name: str
    item_type: str
    tax_type: str
    archived: bool


def list_items(
    db: Session, company_id: uuid.UUID, *, include_archived: bool = False
) -> list[ItemInfo]:
    """公司的商品清單（依建立順序）；與 `GET /items` 共用同一個查詢。"""
    rows = db.execute(
        items.base_query(company_id, include_archived=include_archived).order_by(ItemRow.seq)
    ).scalars()
    return [
        ItemInfo(
            r.id, r.code, r.barcode, r.name, r.item_type, r.tax_type, r.archived_at is not None
        )
        for r in rows
    ]


def opening_value(db: Session, company_id: uuid.UUID) -> dict[str, int]:
    """期初開帳異動的 `inflow_value_minor` 依商品種類合計（作廢的反向異動為負數，一併相加）；
    合計為 0 的種類不列出。"""
    rows = db.execute(
        text(
            "SELECT i.item_type, sum(m.inflow_value_minor) FROM inv_move m "
            "JOIN inv_item i ON i.workspace_id = m.workspace_id AND i.id = m.item_id "
            "WHERE m.workspace_id = :c AND m.move_kind = 'opening' "
            "AND m.inflow_value_minor IS NOT NULL GROUP BY i.item_type ORDER BY i.item_type"
        ),
        {"c": company_id},
    ).all()
    return {kind: int(total) for kind, total in rows if total}


def default_warehouse_id(db: Session, company_id: uuid.UUID) -> uuid.UUID:
    """最早建立、未封存、`kind = "warehouse"` 的倉庫（建立公司時的總倉）。"""
    found = db.execute(
        select(WarehouseRow.id)
        .where(
            WarehouseRow.workspace_id == company_id,
            WarehouseRow.kind == "warehouse",
            WarehouseRow.archived_at.is_(None),
        )
        .order_by(WarehouseRow.seq)
        .limit(1)
    ).scalar_one_or_none()
    if found is None:
        raise warehouse_required()
    return found
