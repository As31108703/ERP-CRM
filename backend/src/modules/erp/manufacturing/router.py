"""製造的 HTTP 路由（子專案 2 §5.9），只在正式模式掛上（模組 `manufacturing`）。

- `GET /api/v1/manufacturing/boms?item_id=&status=&cursor=&limit=` → `{items, next_cursor}`
- `GET …/boms/explode?item_id=&qty=` → `{root, totals}`（見 `explode`）
- `GET …/boms/{id}`（含 `lines`、主件與元件的編號、名稱、單位，以及依身分過濾的動作）
- `POST …/boms`、`PATCH …/boms/{id}`、`POST …/boms/{id}/activate|deactivate|copy`
  （後四者需要 `If-Match-Record`）

讀取需要 `manufacturing:read`，寫入需要 `manufacturing:write`。模擬版的路徑
`POST /api/v1/manufacturing/boms` 相同：正式模式的 router 先掛（`app.create_app`），所以
正式模式由這裡處理；模擬版的 `bom.create`、`workOrder.*` 命令在正式模式一律 404。
"""

from typing import Any

from fastapi import APIRouter, Depends

from src.modules.erp.common import master
from src.modules.erp.manufacturing import boms, explode
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MODULE = "manufacturing"
WRITE = "manufacturing:write"

commands.register_production(
    MODULE,
    Command("mfg_bom.create", WRITE, "create", label="新增 BOM"),
    Command("mfg_bom.update", WRITE, "update", label="修改 BOM 草稿"),
    Command("mfg_bom.activate", WRITE, "transition", label="啟用 BOM"),
    Command("mfg_bom.deactivate", WRITE, "transition", label="停用 BOM"),
    Command("mfg_bom.copy", WRITE, "create", label="複製 BOM 成新版本"),
)

router = APIRouter(prefix="/api/v1/manufacturing")
Gate = Depends(commands.available(MODULE))
Read = Depends(company_read("manufacturing:read"))


def _add(path: str, method: str, action: str, fn: master.CommandFn, *, versioned: bool) -> None:
    master.add_command(
        router, path, method=method, action=action, module=MODULE, fn=fn, versioned=versioned
    )


@router.get("/boms", dependencies=[Gate])
def list_boms(
    ctx: CommandContext = Read,
    item_id: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return boms.list_boms(ctx, item_id=item_id, status=status, cursor=cursor, limit=limit)


# 固定路徑排在 `/boms/{rid}` 之前
@router.get("/boms/explode", dependencies=[Gate])
def explode_bom(
    ctx: CommandContext = Read, item_id: str | None = None, qty: str | None = None
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return explode.explode(ctx, item_id, qty)


@router.get("/boms/{rid}", dependencies=[Gate])
def read_bom(rid: str, ctx: CommandContext = Read) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return boms.bom_out(ctx, boms.get_bom(ctx, rid))


_add("/boms", "POST", "mfg_bom.create", boms.create_bom, versioned=False)
_add("/boms/{rid}", "PATCH", "mfg_bom.update", boms.update_bom, versioned=True)
_add("/boms/{rid}/activate", "POST", "mfg_bom.activate", boms.activate_bom, versioned=True)
_add("/boms/{rid}/deactivate", "POST", "mfg_bom.deactivate", boms.deactivate_bom, versioned=True)
_add("/boms/{rid}/copy", "POST", "mfg_bom.copy", boms.copy_bom, versioned=True)
