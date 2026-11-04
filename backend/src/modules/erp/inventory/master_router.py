"""商品與倉庫的 HTTP 路由（子專案 2 §5.3、§5.4），只在正式模式掛上（模組 `inventory`）。

- `GET /api/v1/inventory/items?q=&item_type=&lot_tracked=&include_archived=&cursor=&limit=`、
  `GET …/items/{id}`（含 `bundle_lines`；`purchase_price_minor` 只在 `cost:read` 時出現）
- `POST …/items`、`PATCH …/items/{id}`、`POST …/items/{id}/archive|restore`（紀錄版本
  `If-Match-Record`）
- `POST …/items/match {codes, barcodes}`：批次以編號、條碼找商品（唯讀，`inventory:read`）。
  用 POST 是因為批次可到 1000 筆，放在 query string 會超過網址長度，而且編號可能含空白與中文，
  逐一編碼容易出錯；回應 `{matches: {輸入字串: ItemRef | null}}`。前端不要自己重做正規化。
- `GET …/warehouses?include_archived=`、`POST`、`PATCH …/{id}`、`POST …/{id}/archive`
"""

from typing import Any

from fastapi import APIRouter, Depends

from src.core.problem import ensure
from src.modules.erp.common import master
from src.modules.erp.inventory import items, warehouses
from src.modules.erp.inventory.api import match_items
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read, parse_body, raw_body

MODULE = "inventory"
MATCH_MAX = 1000
MATCH_STRING_MAX = 100
MATCH_BODY_LIMIT = 1024 * 1024

commands.register_production(
    MODULE,
    Command("item.create", "inventory:write", "create", label="新增商品"),
    Command("item.update", "inventory:write", "update", label="修改商品"),
    Command("item.archive", "inventory:write", "transition", label="封存商品"),
    Command("item.restore", "inventory:write", "transition", label="還原商品"),
    Command("warehouse.create", "inventory:manage", "create", label="新增倉庫"),
    Command("warehouse.update", "inventory:manage", "update", label="修改倉庫"),
    Command("warehouse.archive", "inventory:manage", "transition", label="封存倉庫"),
)

router = APIRouter(prefix="/api/v1/inventory")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read("inventory:read"))


def _add(path: str, method: str, action: str, fn: master.CommandFn, *, versioned: bool) -> None:
    master.add_command(
        router, path, method=method, action=action, module=MODULE, fn=fn, versioned=versioned
    )


_add("/items", "POST", "item.create", items.create_item, versioned=False)
_add("/items/{rid}", "PATCH", "item.update", items.update_item, versioned=True)
_add("/items/{rid}/archive", "POST", "item.archive", items.archive_item, versioned=True)
_add("/items/{rid}/restore", "POST", "item.restore", items.restore_item, versioned=True)
_add("/warehouses", "POST", "warehouse.create", warehouses.create_warehouse, versioned=False)
_add("/warehouses/{rid}", "PATCH", "warehouse.update", warehouses.update_warehouse, versioned=True)
_add(
    "/warehouses/{rid}/archive",
    "POST",
    "warehouse.archive",
    warehouses.archive_warehouse,
    versioned=True,
)


@router.get("/items", dependencies=[Gate])
def list_items(
    ctx: CommandContext = Read,
    q: str | None = None,
    item_type: str | None = None,
    lot_tracked: str | None = None,
    include_archived: bool = False,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return items.list_items(
        ctx,
        q=q,
        item_type=item_type,
        lot_tracked=lot_tracked,
        include_archived=include_archived,
        cursor=cursor,
        limit=limit,
    )


@router.get("/items/{rid}", dependencies=[Gate])
def read_item(rid: str, ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return items.item_out(ctx, items.get_item(ctx, rid), with_lines=True)


def _strings(body: dict[str, Any], key: str) -> list[str]:
    value = body.get(key, [])
    ensure(
        isinstance(value, list)
        and all(isinstance(s, str) and len(s) <= MATCH_STRING_MAX for s in value),
        422,
        "query_invalid",
        "查詢條件不正確",
    )
    return value


@router.post("/items/match", dependencies=[Gate])
def match(raw: bytes = Depends(raw_body), ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    body = parse_body(raw, MATCH_BODY_LIMIT)
    master.only_keys(body, {"codes", "barcodes"})
    codes, barcodes = _strings(body, "codes"), _strings(body, "barcodes")
    ensure(
        len(codes) + len(barcodes) <= MATCH_MAX,
        422,
        "too_many_inputs",
        f"一次最多比對 {MATCH_MAX} 筆",
    )
    found = match_items(ctx, set(codes), set(barcodes))
    return {
        "matches": {
            s: (
                {
                    "item_id": str(ref.item_id),
                    "item_type": ref.item_type,
                    "tax_type": ref.tax_type,
                    "archived": ref.archived,
                }
                if ref is not None
                else None
            )
            for s, ref in found.items()
        }
    }


@router.get("/warehouses", dependencies=[Gate])
def read_warehouses(ctx: CommandContext = Read, include_archived: bool = False) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return warehouses.list_warehouses(ctx, include_archived=include_archived)
