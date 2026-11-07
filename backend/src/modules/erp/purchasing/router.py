"""採購的 HTTP（子專案 2 §5.5），只在正式模式掛上（模組 `purchasing`，讀取 `purchasing:read`、
寫入 `purchasing:write`）。

單據（`routes.mount`，形狀見 `common.routes`）：
- 採購單 `/api/v1/purchasing/orders`：`po.create|update|confirm|close|void`
- 進貨單 `/api/v1/purchasing/receipts`：`receipt.create|update|post|void|set_supplier_invoice`
- 進貨退出 `/api/v1/purchasing/returns`：`purchase_return.create|update|post|void`

補貨建議：
- `GET /api/v1/purchasing/replenishment` → `{items: [{item_id, item_code, item_name, unit,
  supplier_id, supplier_name, qty, available, on_order, reorder_point, reason, estimated_minor}]}`
  （`estimated_minor` 只有 `cost:read` 看得到，沒有權限時是 null）
- `POST /api/v1/purchasing/replenishment/create_orders`（`replenish.create_orders`，
  `{warehouse_id?, lines: [{item_id, supplier_id, qty}]}`）
"""

import uuid
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select

from src.modules.erp.common import master, routes
from src.modules.erp.common.qty import format_qty
from src.modules.erp.common.visibility import can_see_cost
from src.modules.erp.inventory import availability
from src.modules.erp.inventory.entity import ItemRow
from src.modules.erp.purchasing import lines, orders, receipts, replenishment, returns
from src.modules.erp.purchasing.entity import OrderRow, ReceiptRow, ReturnRow
from src.platform import audit, commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MODULE = lines.MODULE
BASE = "/api/v1/purchasing"
WRITE = "purchasing:write"
READ = "purchasing:read"

commands.register_production(
    MODULE,
    Command("po.create", WRITE, "create", label="新增採購單"),
    Command("po.update", WRITE, "update", label="修改採購單"),
    Command("po.confirm", WRITE, "transition", label="確認採購單"),
    Command("po.close", WRITE, "transition", label="結案採購單"),
    Command("po.void", WRITE, "transition", label="作廢採購單"),
    Command("receipt.create", WRITE, "create", label="新增進貨單"),
    Command("receipt.update", WRITE, "update", label="修改進貨單"),
    Command("receipt.post", WRITE, "transition", label="過帳進貨單"),
    Command("receipt.void", WRITE, "transition", label="作廢進貨單"),
    Command("receipt.set_supplier_invoice", WRITE, "update", label="補填供應商發票"),
    Command("purchase_return.create", WRITE, "create", label="新增進貨退出單"),
    Command("purchase_return.update", WRITE, "update", label="修改進貨退出單"),
    Command("purchase_return.post", WRITE, "transition", label="過帳進貨退出單"),
    Command("purchase_return.void", WRITE, "transition", label="作廢進貨退出單"),
    Command("replenish.create_orders", WRITE, "create", label="補貨建議轉採購單"),
)
audit.register_target("replenish", "補貨建議")

router = APIRouter(prefix=BASE)
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read(READ))


def _mount(path: str, prefix: str, model: type[Any], mod: Any, verbs: dict[str, Any]) -> None:
    routes.mount(
        router,
        routes.DocResource(
            base=path,
            action_prefix=prefix,
            module=MODULE,
            read_permission=READ,
            model=model,
            create=mod.create,
            update=mod.update,
            verbs={verb: (f"{prefix}.{verb}", fn) for verb, fn in verbs.items()},
            out=mod.out,
            summary=mod.summary,
        ),
    )


_mount(
    "/orders",
    orders.PREFIX,
    OrderRow,
    orders,
    {"confirm": orders.confirm, "close": orders.close, "void": orders.void},
)
_mount(
    "/receipts",
    receipts.PREFIX,
    ReceiptRow,
    receipts,
    {
        "post": receipts.post,
        "void": receipts.void,
        "set_supplier_invoice": receipts.set_supplier_invoice,
    },
)
_mount("/returns", returns.PREFIX, ReturnRow, returns, {"post": returns.post, "void": returns.void})

master.add_command(
    router,
    "/replenishment/create_orders",
    method="POST",
    action="replenish.create_orders",
    module=MODULE,
    fn=replenishment.create_orders,
    versioned=False,
)


@router.get("/replenishment", dependencies=[Gate])
def read_replenishment(ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    company = ctx.require_workspace()
    found = replenishment.suggestions(ctx.db, company.id)
    ids = [s.item_id for s in found]
    stmt = select(ItemRow).where(ItemRow.workspace_id == company.id, ItemRow.id.in_(ids))
    items = {r.id: r for r in ctx.db.execute(stmt).scalars()}
    avail = availability.available(ctx.db, company.id, ids)
    coming = replenishment.on_order(ctx.db, company.id, ids)
    names = lines.party_names(ctx, {s.supplier_id for s in found if s.supplier_id})
    out = []
    for s in found:
        item = items[s.item_id]
        supplier: uuid.UUID | None = s.supplier_id
        row = {
            "item_id": str(s.item_id),
            "item_code": item.code,
            "item_name": item.name,
            "unit": item.stock_unit,
            "supplier_id": str(supplier) if supplier else None,
            "supplier_name": names.get(supplier) if supplier else None,
            "qty": format_qty(s.qty),
            "available": format_qty(avail.get(s.item_id, Decimal(0))),
            "on_order": format_qty(coming.get(s.item_id, (Decimal(0), Decimal(0)))[0]),
            "reorder_point": format_qty(Decimal(item.reorder_point)),
            "reason": s.reason,
            # 沒有 `cost:read` 時是 null（鍵仍在，前端以 null 判斷不顯示）
            "estimated_minor": s.estimated_minor if can_see_cost(ctx) else None,
        }
        out.append(row)
    return {"items": out}
