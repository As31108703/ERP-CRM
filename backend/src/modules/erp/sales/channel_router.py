"""通路帳號的 HTTP 路由（子專案 2 §5.3，藍圖 #29），只在正式模式掛上（模組 `sales`）。

`GET|POST /api/v1/sales/channel-accounts`、`PATCH …/{id}`、`POST …/{id}/archive`
（`If-Match-Record` 是通路帳號的 `row_version`）。
"""

from typing import Any

from fastapi import APIRouter, Depends

from src.modules.erp.common import master
from src.modules.erp.sales import channels
from src.platform import commands
from src.platform.commands import Command
from src.platform.context import CommandContext
from src.platform.pipeline import company_read

MODULE = "sales"

commands.register_production(
    MODULE,
    Command("channel_account.create", "sales:write", "create", label="新增通路帳號"),
    Command("channel_account.update", "sales:write", "update", label="修改通路帳號"),
    Command("channel_account.archive", "sales:write", "transition", label="封存通路帳號"),
)

router = APIRouter(prefix="/api/v1/sales")
BASE = "/channel-accounts"

for _path, _method, _action, _fn, _versioned in (
    (BASE, "POST", "channel_account.create", channels.create_channel, False),
    (f"{BASE}/{{rid}}", "PATCH", "channel_account.update", channels.update_channel, True),
    (f"{BASE}/{{rid}}/archive", "POST", "channel_account.archive", channels.archive_channel, True),
):
    master.add_command(
        router, _path, method=_method, action=_action, module=MODULE, fn=_fn, versioned=_versioned
    )


@router.get(BASE, dependencies=[Depends(commands.available(MODULE))])
def list_channel_accounts(
    ctx: CommandContext = Depends(company_read("sales:read")), include_archived: bool = False
) -> dict[str, Any]:
    master.require_module(ctx, MODULE)
    return channels.list_channels(ctx, include_archived=include_archived)
