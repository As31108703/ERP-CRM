"""開放 API 的商品與可賣量（裁定 R-6）。

- `products(ctx, code, cursor, limit)`：子專案 2 `inventory.items.base_query(company_id,
  include_archived=False)`（只有未封存的商品），不列系統的運費商品（`SHIPPING_CODE`：運費請填
  `amounts.shipping_fee_buyer`，不是品項）；`code` 以 `normalize_code` 正規化後與
  `code_key` 完全相符；依 `seq` 分頁（`cursor` 是上一頁最後一筆的 `seq`）。輸出 `{items: [{code,
  name, unit = stock_unit, unit_price_cents = sale_price_minor, tax_type}], next_cursor}`。
- `inventory(ctx, code, warehouse_code, cursor, limit)`：`inventory.available`（可賣量 = 在庫 −
  已承諾），輸出十進位字串，`{items, next_cursor}`。`code` 沒給時依 `seq` 分頁列出未封存、有庫存
  概念的商品（勞務不列，所以一頁可能少於 `limit` 筆，以 `next_cursor` 是否為 null 判斷結束）；
  `warehouse_code` 給了只算那個倉庫（找不到 422 `warehouse_unknown`），沒給是所有可出貨倉庫
  的合計。
不另做商品對照：商品編號就是權威鍵。
"""

import re
import uuid
from typing import Any

from sqlalchemy import select

from src.core.problem import Problem
from src.modules.developer.open_api.query import parse_limit, query_invalid
from src.modules.erp.common.qty import format_qty
from src.modules.erp.inventory import api as inventory_api
from src.modules.erp.inventory import items as inventory_items
from src.modules.erp.inventory.bootstrap import SHIPPING_CODE
from src.modules.erp.inventory.entity import ItemRow, WarehouseRow
from src.platform.context import CommandContext

_SEQ_RE = re.compile(r"[0-9]{1,18}", re.ASCII)
CODE_MAX = 200


def _code_key(code: str) -> str:
    if len(code) > CODE_MAX:
        raise query_invalid()
    return inventory_api.normalize_code(code)


def _page(
    ctx: CommandContext, code: str | None, cursor: str | None, limit: str | None
) -> tuple[list[ItemRow], str | None]:
    """未封存、不是系統運費的商品，依 `seq` 分頁；回傳 (這一頁, next_cursor)。"""
    company_id = ctx.require_workspace().id
    n = parse_limit(limit)
    stmt = inventory_items.base_query(company_id, include_archived=False).where(
        ItemRow.code_key != inventory_api.normalize_code(SHIPPING_CODE)
    )
    if code:
        stmt = stmt.where(ItemRow.code_key == _code_key(code))
    if cursor:
        if _SEQ_RE.fullmatch(cursor) is None:
            raise query_invalid()
        stmt = stmt.where(ItemRow.seq > int(cursor))  # type: ignore[operator]
    rows = list(ctx.db.execute(stmt.order_by(ItemRow.seq).limit(n + 1)).scalars())
    more = len(rows) > n
    rows = rows[:n]
    return rows, (str(rows[-1].seq) if more else None)


def products(
    ctx: CommandContext, code: str | None, cursor: str | None, limit: str | None
) -> dict[str, Any]:
    rows, next_cursor = _page(ctx, code, cursor, limit)
    return {
        "items": [
            {
                "code": r.code,
                "name": r.name,
                "unit": r.stock_unit,
                "unit_price_cents": r.sale_price_minor,
                "tax_type": r.tax_type,
            }
            for r in rows
        ],
        "next_cursor": next_cursor,
    }


def _warehouse(ctx: CommandContext, warehouse_code: str) -> WarehouseRow:
    company_id = ctx.require_workspace().id
    found = ctx.db.execute(
        select(WarehouseRow).where(
            WarehouseRow.workspace_id == company_id,
            WarehouseRow.code_key == _code_key(warehouse_code),
            WarehouseRow.archived_at.is_(None),  # type: ignore[union-attr]
        )
    ).scalar_one_or_none()
    if found is None:
        raise Problem(422, "warehouse_unknown", "找不到這個倉庫代號")
    return found


def inventory(
    ctx: CommandContext,
    code: str | None,
    warehouse_code: str | None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    company_id = ctx.require_workspace().id
    rows, next_cursor = _page(ctx, code, cursor, limit)
    warehouse = _warehouse(ctx, warehouse_code) if warehouse_code else None
    ids: list[uuid.UUID] = [r.id for r in rows]
    amounts = inventory_api.available(
        ctx.db, company_id, ids, [warehouse.id] if warehouse is not None else None
    )
    return {
        "items": [
            {
                "code": r.code,
                "available": format_qty(amounts[r.id]),
                "warehouse_code": warehouse.code if warehouse is not None else None,
            }
            for r in rows
            if r.id in amounts  # 勞務沒有可賣量
        ],
        "next_cursor": next_cursor,
    }
